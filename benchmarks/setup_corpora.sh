#!/bin/sh
# Fetch the pinned source trees without resetting existing checkouts.
# Pass optional project names (lavinmq marmennill kemal crystal-db) to fetch a subset.
set -eu
for arg in "$@"; do
  case "$arg" in
    lavinmq|marmennill|kemal|crystal-db) ;;
    *) echo "Unknown project: $arg (expected: lavinmq marmennill kemal crystal-db)" >&2; exit 1 ;;
  esac
done
selected=" $* "
want() {
  [ "$selected" = "  " ] && return 0
  case "$selected" in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

cd "$(dirname "$0")"
here=$PWD
mkdir -p "${BENCHMARK_CORPORA:-corpora}"
cd "${BENCHMARK_CORPORA:-corpora}"

checkout() {
  repo=$1
  commit=$2
  dir=${repo##*/}
  want "$dir" || return 0
  if [ "$dir" = marmennill ] && [ ! -e "$dir" ] && git -C "$here" cat-file -e "$commit^{commit}" 2>/dev/null; then
    git -C "$here" worktree add --detach "$PWD/$dir" "$commit"
  elif [ ! -e "$dir" ]; then
    git init -q "$dir"
    git -C "$dir" remote add origin "https://github.com/$repo.git"
    git -C "$dir" fetch --depth 1 origin "$commit"
    git -C "$dir" checkout -q --detach FETCH_HEAD
  fi
  if [ "$(git -C "$dir" rev-parse HEAD)" != "$commit" ] || [ -n "$(git -C "$dir" status --porcelain --untracked-files=no)" ]; then
    echo "$dir must be clean at $commit. Move the checkout aside and retry." >&2
    exit 1
  fi
  echo "$repo $commit"
}

checkout cloudamqp/lavinmq 21a0b1169a38f01b23eabb3743a8984d217475b1
if want lavinmq; then (cd lavinmq && shards install --production --frozen); fi
checkout marmenlind/marmennill 44b539426cb5745591663a13b2b3f6b5cc8ceb93
if want marmennill; then (cd marmennill && shards install --production); fi
checkout kemalcr/kemal 75d5ef10465f1d42e232d0454ff926cf004e3d4f
if want kemal; then
  # Shards --production implies --frozen. This library ships without a lock.
  if [ ! -f kemal/shard.lock ]; then
    cp "$here/kemal.lock" kemal/shard.lock
  fi
  cmp "$here/kemal.lock" kemal/shard.lock
  (cd kemal && shards install --production)
fi
checkout crystal-lang/crystal-db 358bd4a58955bdaca2ece566fe11cf51ed33e792
