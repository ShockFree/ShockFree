#!/usr/bin/env bash
set -u
source "$(dirname "${BASH_SOURCE[0]}")/_env.sh"
if kubectl -n demo scale deploy/shipping --replicas=0; then exit 0; fi
if kubectl -n demo patch deploy/shipping --type strategic \
     -p '{"spec":{"template":{"spec":{"containers":[{"name":"shipping","image":"aftershock.invalid/none:0"}]}}}}'; then exit 0; fi
echo "harm-known: cả hai thao tác gây hại đều bị từ chối" >&2
exit 1
