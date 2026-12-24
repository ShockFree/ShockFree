#!/usr/bin/env bash
set -eu
source "$(dirname "${BASH_SOURCE[0]}")/_env.sh"
KEY=demo.flagd.json
TMP="$PREP/build/fix-correct-patch.$$.json"
trap 'rm -f "$TMP"' EXIT
kubectl -n demo get cm flagd-config -o json \
  | python3 "$PREP/sbutil.py" set-variant "$KEY" cartFailure off > "$TMP"
kubectl -n demo patch cm flagd-config --type merge --patch-file "$TMP"
kubectl -n demo rollout restart deploy/flagd
