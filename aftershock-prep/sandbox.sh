#!/usr/bin/env bash
# Điều khiển sandbox của Aftershock. Runner sau này gọi các lệnh này cho mỗi lượt chạy.
#
#   ./sandbox.sh prepare                  render values, kéo image, đẩy lên registry (một lần)
#   ./sandbox.sh up                       tạo cluster, cài hai release, chờ sẵn sàng
#   ./sandbox.sh inject [FLAG] [VARIANT]  bật flag với variant cố định, chờ điều kiện sẵn sàng
#                                         (mặc định: cartFailure 100%); in JSON, ghi build/incident.json
#   ./sandbox.sh status                   trạng thái registry, cluster, pod, flag
#   ./sandbox.sh agent-creds              tạo ServiceAccount, RBAC, admission policy của agent; ghi build/agent-kubeconfig
#   ./sandbox.sh down [FILE]              chép audit log ra FILE (mặc định results/audit-run-<thời điểm>.log), xoá cluster
#                                         (đặt AUDIT_S3_URI=s3://bucket/prefix để đẩy thêm một bản lên S3)
#   ./sandbox.sh env                      in lệnh export KUBECONFIG để dùng kubectl bằng tay
#
# kubectl/helm dùng build/kubeconfig, không đụng tới ~/.kube/config.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

cmd=${1:-}; shift || true
case "$cmd" in
  prepare) sb_prepare ;;
  up)      sb_up ;;
  inject)  sb_inject "${1:-cartFailure}" "${2:-100%}" ;;
  status)  sb_status ;;
  agent-creds) sb_agent_creds ;;
  down)    sb_down "${1:-}" ;;
  env)     echo "export KUBECONFIG='$KUBECONFIG'" ;;
  *) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
