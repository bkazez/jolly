#!/bin/bash
# Build the queue into ~/bin/stile, then link every tool in bin/ into ~/bin, where hooks, jobs and sessions call it by name.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p ~/bin

go="$(command -v go || true)"
for g in /opt/homebrew/bin/go /usr/local/go/bin/go ~/.local/bin/go ~/.local/go/bin/go; do
  [ -n "$go" ] && break
  [ -x "$g" ] && go="$g"
done
if [ -z "$go" ]; then
  echo "install.sh: no go toolchain (brew install go, from the dotfiles Brewfile); ~/bin/stile not built" >&2
  exit 1
fi
# A leader watches ~/bin/stile and replaces itself when it changes: the new binary lands whole, by rename.
new="$(mktemp ~/bin/.stile.XXXXXX)"
trap 'rm -f "$new"' EXIT
(cd "$here/go" && "$go" build -trimpath -o "$new" ./cmd/stile)
if cmp -s "$new" ~/bin/stile; then
  rm -f "$new"
else
  chmod 755 "$new"
  mv -f "$new" ~/bin/stile
fi
echo "BUILD ~/bin/stile ($("$go" env GOVERSION))"

for f in "$here"/bin/*; do
  [ -f "$f" ] && [ -x "$f" ] || continue
  ln -sfn "$f" ~/bin/"$(basename "$f")"
done
echo "LINK ~/bin/* -> $here/bin/* ($(ls "$here/bin" | wc -l | tr -d ' ') tools)"
