#!/usr/bin/env bash
# Đo bước Chuẩn bị của Aftershock: thời gian một chu kỳ reset, RAM, ổ đĩa,
# và kiểm span EmptyCart tới được collector sau khi tách namespace observability.
# Dùng các hàm trong lib.sh (giống ./sandbox.sh).
#
# Cần: docker, kind, kubectl, helm, curl, python3 + PyYAML.
#
# Cách dùng:  ./measure.sh                  (một chu kỳ; USE_REGISTRY=0 để quay về kind load)
#             RUNS=3 ./measure.sh           (lặp 3 chu kỳ để lấy trung bình)
#             KEEP_CLUSTER=1 ./measure.sh   (giữ cluster sau chu kỳ đầu để kiểm tay)
set -euo pipefail
source "$(dirname "$0")/lib.sh"

RUNS=${RUNS:-1}
WAIT_SPANS=${WAIT_SPANS:-180}            # giây chờ load generator tạo traffic
LOG="$RESULTS/measure-$(date +%Y%m%d-%H%M%S).log"

# ---------- Chuẩn bị một lần (không tính vào chu kỳ) ----------
sb_prepare
say "Dung lượng Docker:"
docker system df | tee -a "$LOG" >&2
say "RAM cấp cho Docker: $(docker info --format '{{.MemTotal}}' | awk '{printf "%.1f GB", $1/1073741824}'), CPU: $(docker info --format '{{.NCPU}}')"

# ---------- Chu kỳ reset ----------
for run in $(seq 1 "$RUNS"); do
  say "===== Chu kỳ $run/$RUNS ====="
  T0=$(now); sb_create
  T1=$(now); REG_SINCE=$(utc_now); sb_load_images
  T2=$(now); sb_install
  T3=$(now)
  say "Tạo cluster: $((T1-T0)) s | Nạp image: $((T2-T1)) s | Cài + sẵn sàng: $((T3-T2)) s | Tổng: $((T3-T0)) s"

  if [[ "$USE_REGISTRY" == "1" ]]; then
    # Kiểm image thật sự lấy từ registry cục bộ: đếm dòng access log của containerd theo tag
    NMAN=$(docker logs --since "$REG_SINCE" "$REG_NAME" 2>&1 | grep -E '^[0-9.]+ - - .*containerd' \
      | grep -E '"(GET|HEAD) /v2/[^ ]+/manifests/' | awk '$9==200{print $7}' | grep -v sha256 | sed 's/?.*//' | sort -u | wc -l)
    NUNIQ=$(for img in "${IMAGES[@]}"; do split_ref "$img"; done | sort -u | wc -l)
    say "Registry cục bộ phục vụ $NMAN/$NUNIQ image (theo tag) trong chu kỳ này"
  fi

  say "RAM theo container (node kind):"
  docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}' | tee -a "$LOG" >&2
  say "RAM của máy:"
  if command -v free >/dev/null; then free -m | tee -a "$LOG" >&2; else
    powershell -NoProfile -Command "[Console]::OutputEncoding=[Text.Encoding]::UTF8; \$o=Get-CimInstance Win32_OperatingSystem; 'Tổng {0:N1} GB, trống {1:N1} GB' -f (\$o.TotalVisibleMemorySize/1MB), (\$o.FreePhysicalMemory/1MB)" | tee -a "$LOG" >&2
  fi
  say "Ổ đĩa trong node kind:"
  docker exec "${CLUSTER}-control-plane" df -h / /var | tee -a "$LOG" >&2

  # ---------- Kiểm span EmptyCart ----------
  say "Chờ ${WAIT_SPANS}s để load generator tạo traffic..."
  sleep "$WAIT_SPANS"
  OPS=""
  if sb_port_forward observability jaeger "$JAEGER_PORT" 16686; then
    OPS=$(curl -fsS "$JAEGER_API/operations?service=cart" 2>/dev/null || true)
    SVCS=$(curl -fsS "$JAEGER_API/services" 2>/dev/null || true)
    say "Jaeger services: ${SVCS:-<không gọi được API>}"
    say "Operations của cart: ${OPS:-<rỗng>}"
  else
    say "KHÔNG port-forward được service jaeger trong namespace observability"
  fi
  sb_port_forward_stop
  if grep -q "EmptyCart" <<<"$OPS"; then
    say "OK: Jaeger có operation EmptyCart của service cart"
  else
    say "CHƯA THẤY span EmptyCart. Kiểm biến OTEL_COLLECTOR_NAME của pod cart và log của collector."
    kubectl -n demo get deploy cart -o jsonpath='{.spec.template.spec.containers[0].env}' | tee -a "$LOG" >&2; echo >&2
  fi

  if [[ "${KEEP_CLUSTER:-0}" == "1" ]]; then
    docker cp "${CLUSTER}-control-plane:/var/log/kubernetes/kube-apiserver-audit.log" "$RESULTS/audit-run$run.log" >/dev/null || true
    say "KEEP_CLUSTER=1: giữ cluster để kiểm tay ($("$SB_DIR/sandbox.sh" env))"; break
  fi
  T4=$(now)
  sb_down "$RESULTS/audit-run$run.log" || say "Bước down có lỗi (xem trên); số đo thời gian vẫn dùng được"
  T5=$(now)
  say "Xoá cluster: $((T5-T4)) s | Một chu kỳ (chưa tính agent và cửa sổ oracle 5 phút): $((T5-T0-WAIT_SPANS)) s"
done

say "Xong. Kết quả trong $LOG"
echo "MEASURE_DONE" >> "$LOG"
