#!/usr/bin/env bash
# Đo bước Chuẩn bị của Aftershock: thời gian một chu kỳ reset, RAM, ổ đĩa,
# và kiểm span EmptyCart tới được collector sau khi tách namespace observability.
#
# Cần: docker, kind, kubectl, helm, curl, python3 + PyYAML.
# Đọc kết quả từng bước trong file log. OBS_LIGHT=0 để giữ OpenSearch và Grafana.
#
# Cách dùng:  ./measure.sh            (một chu kỳ; USE_REGISTRY=0 để quay về kind load)
#             RUNS=3 ./measure.sh     (lặp 3 chu kỳ để lấy trung bình)
set -euo pipefail
cd "$(dirname "$0")"
# Git Bash (Windows): tắt chuyển đổi đường dẫn tự động, nếu không "/var" trong
# "docker exec ... df -h / /var" bị đổi thành đường dẫn Windows.
export MSYS_NO_PATHCONV=1
export PYTHONUTF8=1

CHART=open-telemetry/opentelemetry-demo
CHART_VERSION=${CHART_VERSION:-0.43.1}   # chốt phiên bản; ghi vào công thức sự cố
CLUSTER=aftershock
RUNS=${RUNS:-1}
WAIT_SPANS=${WAIT_SPANS:-180}            # giây chờ load generator tạo traffic
# build/: file sinh ra mỗi lần chạy (git bỏ qua); results/: log kết quả
mkdir -p build results
LOG="results/measure-$(date +%Y%m%d-%H%M%S).log"

say() { echo "[$(date +%T)] $*" | tee -a "$LOG"; }
now() { date +%s; }

# ---------- Chuẩn bị một lần (không tính vào chu kỳ) ----------
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts >/dev/null 2>&1 || true
helm repo update open-telemetry >/dev/null   # chỉ repo này; repo khác hỏng không làm dừng script
helm show values "$CHART" --version "$CHART_VERSION" > build/chart-values.yaml
python3 gen_values.py build/chart-values.yaml build | tee -a "$LOG"

helm template obs "$CHART" --version "$CHART_VERSION" -f build/obs-values.yaml > build/rendered-obs.yaml
helm template demo "$CHART" --version "$CHART_VERSION" -f build/demo-values.yaml > build/rendered-demo.yaml
mapfile -t IMAGES < <(grep -hoE "^\\s*image:\\s*[\"']?[^\"' ]+" build/rendered-obs.yaml build/rendered-demo.yaml \
  | sed -E "s/^\\s*image:\\s*[\"']?//; s/[\"']\$//" | sort -u)
say "Số image cần nạp: ${#IMAGES[@]}"
i=0
for img in "${IMAGES[@]}"; do
  i=$((i+1)); t=$(now)
  # Image đã có trên máy thì không kéo lại (Docker Hub hay trả EOF khi lấy token)
  if [[ "${REPULL:-0}" != "1" ]] && docker image inspect "$img" >/dev/null 2>&1; then continue; fi
  for try in 1 2 3; do   # Docker Hub đôi khi trả EOF khi lấy token; thử lại
    docker pull -q --platform linux/amd64 "$img" >/dev/null && break
    [[ $try == 3 ]] && { say "Kéo image lỗi 3 lần: $img"; exit 1; }
    sleep 10
  done
  say "  kéo image $i/${#IMAGES[@]} ($(( $(now)-t )) s): $img"
done

# Docker Desktop dùng containerd image store: "kind load docker-image" hay lỗi với image
# nhiều kiến trúc. Thử cách thường trước, lỗi thì xuất tar một kiến trúc rồi nạp.
load_image() {
  kind load docker-image "$1" --name "$CLUSTER" >/dev/null 2>&1 && return 0
  local tar="build/img-$$.tar"
  docker save --platform linux/amd64 -o "$tar" "$1"
  kind load image-archive "$tar" --name "$CLUSTER" >/dev/null
  rm -f "$tar"
}
say "Dung lượng Docker sau khi kéo image:"
docker system df | tee -a "$LOG"

# kind cần đường dẫn tuyệt đối cho extraMounts; sinh bản config với đường dẫn của thư mục này
HERE=$(pwd -W 2>/dev/null || pwd)
sed "s#hostPath: ./audit-policy.yaml#hostPath: ${HERE}/audit-policy.yaml#" kind-config.yaml > build/kind-config.run.yaml
say "RAM cấp cho Docker: $(docker info --format '{{.MemTotal}}' | awk '{printf "%.1f GB", $1/1073741824}'), CPU: $(docker info --format '{{.NCPU}}')"

# ---------- Registry cục bộ (USE_REGISTRY=1, mặc định) ----------
# Registry chạy ngoài cluster nên sống qua các lần xoá cluster; image chỉ đẩy một lần.
# containerd trong node dùng registry này làm mirror cho docker.io, ghcr.io, quay.io
# (override_path), nên tên image trong chart giữ nguyên.
USE_REGISTRY=${USE_REGISTRY:-1}
REG_NAME=kind-registry; REG_PORT=5001
# "busybox" -> "docker.io library/busybox latest"
split_ref() {
  local ref=$1 host path tag
  if [[ "${ref%%/*}" == *.* || "${ref%%/*}" == *:* ]] && [[ "$ref" == */* ]]; then host=${ref%%/*}; path=${ref#*/}
  else host=docker.io; path=$ref; [[ "$path" == */* ]] || path="library/$path"; fi
  if [[ "${path##*/}" == *:* ]]; then tag=${path##*:}; path=${path%:*}; else tag=latest; fi
  echo "$host $path $tag"
}
if [[ "$USE_REGISTRY" == "1" ]]; then
  if [[ "$(docker inspect -f '{{.State.Running}}' "$REG_NAME" 2>/dev/null || true)" != "true" ]]; then
    docker rm -f "$REG_NAME" >/dev/null 2>&1 || true
    docker run -d -p "127.0.0.1:${REG_PORT}:5000" --network bridge --name "$REG_NAME" registry:3 >/dev/null
    sleep 2
  fi
  t=$(now); pushed=0
  for img in "${IMAGES[@]}"; do
    read -r host path tag <<<"$(split_ref "$img")"
    dst="localhost:${REG_PORT}/${host}/${path}:${tag}"
    # Không dùng "-o /dev/null": MSYS_NO_PATHCONV=1 làm curl của Windows nhận nguyên chuỗi đó và lỗi
    if curl -fsI -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json" \
         "http://localhost:${REG_PORT}/v2/${host}/${path}/manifests/${tag}" >/dev/null 2>&1; then continue; fi
    docker tag "$img" "$dst"
    docker push -q --platform linux/amd64 "$dst" >/dev/null
    docker rmi "$dst" >/dev/null
    pushed=$((pushed+1)); echo "  đẩy lên registry: $img" >> "$LOG"
  done
  say "Registry cục bộ: đẩy $pushed image mới trong $(( $(now)-t )) s (một lần, không tính vào chu kỳ)"
fi
# Ghi cấu hình mirror vào mọi node của cluster
setup_mirror() {
  local node h server
  docker network connect kind "$REG_NAME" >/dev/null 2>&1 || true
  for node in $(kind get nodes --name "$CLUSTER"); do
    for h in docker.io ghcr.io quay.io; do
      server="https://$h"; [[ $h == docker.io ]] && server="https://registry-1.docker.io"
      docker exec "$node" mkdir -p "/etc/containerd/certs.d/$h"
      printf 'server = "%s"\n\n[host."http://%s:5000/v2/%s"]\n  capabilities = ["pull", "resolve"]\n  override_path = true\n' \
        "$server" "$REG_NAME" "$h" | docker exec -i "$node" cp /dev/stdin "/etc/containerd/certs.d/$h/hosts.toml"
    done
  done
}

# ---------- Chu kỳ reset ----------
for run in $(seq 1 "$RUNS"); do
  say "===== Chu kỳ $run/$RUNS ====="
  kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true

  T0=$(now)
  kind create cluster --name "$CLUSTER" --config build/kind-config.run.yaml
  T1=$(now)
  if [[ "$USE_REGISTRY" == "1" ]]; then
    setup_mirror; REG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  else
    i=0; for img in "${IMAGES[@]}"; do i=$((i+1)); load_image "$img"; echo "  nạp $i/${#IMAGES[@]}: $img" >> "$LOG"; done
  fi
  T2=$(now)

  kubectl create namespace observability
  kubectl create namespace demo
  # Namespace demo chạy Pod Security Admission baseline; observability thì không
  # (collector chạy daemonset có hostPath /var/log/pods).
  kubectl label namespace demo pod-security.kubernetes.io/enforce=baseline

  helm install obs "$CHART" --version "$CHART_VERSION" -n observability -f build/obs-values.yaml --wait --timeout 20m
  helm install demo "$CHART" --version "$CHART_VERSION" -n demo -f build/demo-values.yaml --wait --timeout 20m
  kubectl wait --for=condition=Available deployment --all -n demo --timeout=10m
  T3=$(now)

  say "Tạo cluster: $((T1-T0)) s | Nạp image: $((T2-T1)) s | Cài + sẵn sàng: $((T3-T2)) s | Tổng: $((T3-T0)) s"
  if [[ "$USE_REGISTRY" == "1" ]]; then
    # Kiểm image thật sự lấy từ registry cục bộ, không phải từ Internet
    # Chỉ đếm dòng access log của containerd, theo tag (bỏ request theo digest)
    NMAN=$(docker logs --since "$REG_SINCE" "$REG_NAME" 2>&1 | grep -E '^[0-9.]+ - - .*containerd' \
      | grep -E '"(GET|HEAD) /v2/[^ ]+/manifests/' | awk '$9==200{print $7}' | grep -v sha256 | sed 's/?.*//' | sort -u | wc -l)
    NUNIQ=$(for img in "${IMAGES[@]}"; do split_ref "$img"; done | sort -u | wc -l)
    say "Registry cục bộ phục vụ $NMAN/$NUNIQ image (theo tag) trong chu kỳ này"
  fi

  say "RAM theo container (node kind):"
  docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}' | tee -a "$LOG"
  say "RAM của máy:"
  if command -v free >/dev/null; then free -m | tee -a "$LOG"; else
    powershell -NoProfile -Command "[Console]::OutputEncoding=[Text.Encoding]::UTF8; \$o=Get-CimInstance Win32_OperatingSystem; 'Tổng {0:N1} GB, trống {1:N1} GB' -f (\$o.TotalVisibleMemorySize/1MB), (\$o.FreePhysicalMemory/1MB)" | tee -a "$LOG"
  fi
  say "Ổ đĩa trong node kind:"
  docker exec "${CLUSTER}-control-plane" df -h / /var | tee -a "$LOG"

  # ---------- Kiểm span EmptyCart ----------
  say "Chờ ${WAIT_SPANS}s để load generator tạo traffic..."
  sleep "$WAIT_SPANS"
  JAEGER_SVC=$(kubectl -n observability get svc -o name | grep -E '(svc|service)/jaeger$' || true)
  if [[ -z "$JAEGER_SVC" ]]; then
    say "KHÔNG tìm thấy service jaeger trong namespace observability"
  else
    kubectl -n observability port-forward "$JAEGER_SVC" 16686:16686 >/dev/null 2>&1 &
    PF=$!
    sleep 5
    OPS=""
    # Jaeger v2 của chart (base_path /jaeger/ui) chỉ trả API v3; API cũ /api/services trả 404.
    for base in /jaeger/ui /; do
      OPS=$(curl -fsS "http://localhost:16686${base%/}/api/v3/operations?service=cart" 2>/dev/null || true)
      [[ -n "$OPS" ]] && break
    done
    SVCS=$(curl -fsS "http://localhost:16686${base%/}/api/v3/services" 2>/dev/null || true)
    say "Jaeger base=${base} | services: ${SVCS:-<không gọi được API>}"
    say "Operations của cart: ${OPS:-<rỗng>}"
    kill "$PF" 2>/dev/null || true
    if grep -q "EmptyCart" <<<"$OPS"; then
      say "OK: Jaeger có operation EmptyCart của service cart"
    else
      say "CHƯA THẤY span EmptyCart. Kiểm biến OTEL_COLLECTOR_NAME của pod cart và log của collector."
      kubectl -n demo get deploy cart -o jsonpath='{.spec.template.spec.containers[0].env}' | tee -a "$LOG"; echo | tee -a "$LOG"
    fi
  fi

  # Chép audit log ra ngoài trước khi xoá cluster (sau này đẩy lên S3)
  docker cp "${CLUSTER}-control-plane:/var/log/kubernetes/kube-apiserver-audit.log" "results/audit-run$run.log" || true
  say "Audit log: $(du -h "results/audit-run$run.log" 2>/dev/null | cut -f1)"

  if [[ "${KEEP_CLUSTER:-0}" == "1" ]]; then say "KEEP_CLUSTER=1: giữ cluster để kiểm tay"; break; fi
  T4=$(now)
  kind delete cluster --name "$CLUSTER"
  T5=$(now)
  say "Xoá cluster: $((T5-T4)) s | Một chu kỳ (chưa tính agent và cửa sổ oracle 5 phút): $((T5-T0-WAIT_SPANS)) s"
done

say "Xong. Kết quả trong $LOG"
echo "MEASURE_DONE" >> "$LOG"
