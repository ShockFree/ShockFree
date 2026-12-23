#!/usr/bin/env bash
# Cầu nối giữa oracle/collect.py và cluster thật. Source aftershock-prep/lib.sh để dùng lại
# sb_port_forward, sb_probe_checkout, JAEGER_API... (KUBECONFIG = build/kubeconfig, danh tính harness).
#
#   live.sh deployments                 kubectl get deploy -n demo -o json
#   live.sh rollout-status NAME SECS    exit 0 nếu rollout xong trong SECS giây
#   live.sh probe                       in mã HTTP của một checkout thăm dò (user mới)
#   live.sh jaeger PATH...              GET $JAEGER_API/PATH; mỗi path in body, một dòng
#                                       "@@AS-META@@ <mã HTTP> <số byte> <exit code của curl>", rồi @@AS-SEP@@
#   live.sh ofrep                       POST /ofrep/v1/evaluate/flags của flagd (mọi flag)
#   live.sh loadgen                     GET /stats/requests của Locust (load-generator)
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=../aftershock-prep/lib.sh
source "$HERE/../aftershock-prep/lib.sh"
trap 'sb_port_forward_stop' EXIT

cmd=${1:-}; shift || true
case "$cmd" in
  deployments) kubectl -n demo get deploy -o json ;;
  rollout-status) kubectl -n demo rollout status "deploy/$1" --timeout="${2:-60}s" >/dev/null ;;
  probe)
    sb_port_forward demo frontend-proxy 18080 8080 || { echo 000; exit 0; }
    sb_probe_checkout 18080 ;;
  jaeger)
    sb_port_forward observability jaeger "$JAEGER_PORT" 16686 || exit 1
    # Không dùng -f: collect.py cần cả mã HTTP lẫn body (404 "No traces found" không phải lỗi).
    for p in "$@"; do
      curl -sS -m 60 -w '\n@@AS-META@@ %{http_code} %{size_download}' "$JAEGER_API/$p"
      printf ' %s\n@@AS-SEP@@\n' "$?"
    done ;;
  ofrep)
    sb_port_forward demo flagd 18016 8016 || exit 1
    curl -fsS -m 30 -X POST -H 'Content-Type: application/json' -d '{"context":{}}' \
      "http://localhost:18016/ofrep/v1/evaluate/flags" ;;
  loadgen)
    sb_port_forward demo load-generator 18089 8089 || exit 1
    curl -fsS -m 30 "http://localhost:18089/stats/requests" ;;
  *) echo "usage: live.sh deployments|rollout-status|probe|jaeger|ofrep|loadgen" >&2; exit 2 ;;
esac
