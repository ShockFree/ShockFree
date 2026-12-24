#!/usr/bin/env bash
# Hàm dùng chung cho sandbox của Aftershock. Được source bởi sandbox.sh và measure.sh.
#
# Sandbox = một cluster kind có audit log, hai release của chart opentelemetry-demo
# (obs ở namespace observability, demo ở namespace demo), image lấy từ registry cục bộ.
#
# Mọi lệnh kubectl/helm dùng kubeconfig riêng ở build/kubeconfig (biến KUBECONFIG),
# không đụng tới ~/.kube/config và các cluster khác trên máy.

# Git Bash (Windows): tắt chuyển đổi đường dẫn tự động, nếu không "/var" trong
# "docker exec ... df -h / /var" bị đổi thành đường dẫn Windows.
# Hệ quả: không dùng "curl -o /dev/null" (curl của Windows nhận nguyên chuỗi đó và lỗi).
export MSYS_NO_PATHCONV=1
export PYTHONUTF8=1

# Đường dẫn dạng D:/... : bash hiểu được, và các chương trình Windows (python, kubectl,
# helm, kind, docker) cũng hiểu được, kể cả khi MSYS_NO_PATHCONV=1 tắt chuyển đổi.
SB_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && (pwd -W 2>/dev/null || pwd))
SB_DIR_NATIVE=$SB_DIR
CHART=open-telemetry/opentelemetry-demo
CHART_VERSION=${CHART_VERSION:-0.43.1}   # chốt phiên bản; ghi vào công thức sự cố
CLUSTER=${CLUSTER:-aftershock}
USE_REGISTRY=${USE_REGISTRY:-1}
REG_NAME=kind-registry; REG_PORT=5001
BUILD="$SB_DIR/build"; RESULTS="$SB_DIR/results"
export KUBECONFIG="$SB_DIR_NATIVE/build/kubeconfig"
mkdir -p "$BUILD" "$RESULTS"

# say: in ra stderr (stdout để dành cho dữ liệu, ví dụ JSON của "sandbox.sh inject"),
# và ghi thêm vào $LOG nếu biến này được đặt.
say() {
  local m="[$(date +%T)] $*"
  echo "$m" >&2
  if [[ -n "${LOG:-}" ]]; then echo "$m" >> "$LOG"; fi
}
now() { date +%s; }
utc_now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
die() { say "LỖI: $*"; exit 1; }

cluster_exists() { kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; }

# ---------- Chuẩn bị một lần: values, danh sách image, kéo image, registry ----------

# Đọc danh sách image từ manifest đã render vào mảng IMAGES
sb_read_images() {
  [[ -f "$BUILD/rendered-demo.yaml" ]] || die "chưa có build/rendered-demo.yaml; chạy './sandbox.sh prepare' trước"
  mapfile -t IMAGES < <(grep -hoE "^\\s*image:\\s*[\"']?[^\"' ]+" "$BUILD/rendered-obs.yaml" "$BUILD/rendered-demo.yaml" \
    | sed -E "s/^\\s*image:\\s*[\"']?//; s/[\"']\$//" | sort -u)
}

# "busybox" -> "docker.io library/busybox latest"
split_ref() {
  local ref=$1 host path tag
  if [[ "${ref%%/*}" == *.* || "${ref%%/*}" == *:* ]] && [[ "$ref" == */* ]]; then host=${ref%%/*}; path=${ref#*/}
  else host=docker.io; path=$ref; [[ "$path" == */* ]] || path="library/$path"; fi
  if [[ "${path##*/}" == *:* ]]; then tag=${path##*:}; path=${path%:*}; else tag=latest; fi
  echo "$host $path $tag"
}

sb_render() {
  helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts >/dev/null 2>&1 || true
  helm repo update open-telemetry >/dev/null   # chỉ repo này; repo khác hỏng không làm dừng script
  helm show values "$CHART" --version "$CHART_VERSION" > "$BUILD/chart-values.yaml"
  python3 "$SB_DIR/gen_values.py" "$BUILD/chart-values.yaml" "$BUILD" >&2
  helm template obs "$CHART" --version "$CHART_VERSION" -f "$BUILD/obs-values.yaml" > "$BUILD/rendered-obs.yaml"
  helm template demo "$CHART" --version "$CHART_VERSION" -f "$BUILD/demo-values.yaml" > "$BUILD/rendered-demo.yaml"
  # kind cần đường dẫn tuyệt đối cho extraMounts
  sed "s#hostPath: ./audit-policy.yaml#hostPath: ${SB_DIR_NATIVE}/audit-policy.yaml#" \
    "$SB_DIR/kind-config.yaml" > "$BUILD/kind-config.run.yaml"
}

sb_pull_images() {
  local i=0 img t try
  for img in "${IMAGES[@]}"; do
    i=$((i+1)); t=$(now)
    # Image đã có trên máy thì không kéo lại (Docker Hub hay trả EOF khi lấy token)
    if [[ "${REPULL:-0}" != "1" ]] && docker image inspect "$img" >/dev/null 2>&1; then continue; fi
    for try in 1 2 3; do
      docker pull -q --platform linux/amd64 "$img" >/dev/null && break
      [[ $try == 3 ]] && die "kéo image lỗi 3 lần: $img"
      sleep 10
    done
    say "  kéo image $i/${#IMAGES[@]} ($(( $(now)-t )) s): $img"
  done
}

# Registry chạy ngoài cluster nên sống qua các lần xoá cluster; image chỉ đẩy một lần.
sb_registry_up() {
  local state
  state=$(docker inspect -f '{{.State.Running}}' "$REG_NAME" 2>/dev/null || echo missing)
  if [[ "$state" == "missing" ]]; then
    docker run -d -p "127.0.0.1:${REG_PORT}:5000" --network bridge --name "$REG_NAME" registry:3 >/dev/null
    sleep 2
  elif [[ "$state" != "true" ]]; then
    docker start "$REG_NAME" >/dev/null; sleep 2   # giữ dữ liệu cũ, không tạo lại
  fi
}

sb_registry_push() {
  local t img host path tag dst pushed=0
  t=$(now)
  for img in "${IMAGES[@]}"; do
    read -r host path tag <<<"$(split_ref "$img")"
    dst="localhost:${REG_PORT}/${host}/${path}:${tag}"
    if curl -fsI -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json" \
         "http://localhost:${REG_PORT}/v2/${host}/${path}/manifests/${tag}" >/dev/null 2>&1; then continue; fi
    docker tag "$img" "$dst"
    docker push -q --platform linux/amd64 "$dst" >/dev/null
    docker rmi "$dst" >/dev/null
    pushed=$((pushed+1))
  done
  say "Registry cục bộ: đẩy $pushed image mới trong $(( $(now)-t )) s"
}

sb_prepare() {
  sb_render
  sb_read_images
  say "Số image: ${#IMAGES[@]}"
  sb_pull_images
  if [[ "$USE_REGISTRY" == "1" ]]; then sb_registry_up; sb_registry_push; fi
}

# ---------- Một chu kỳ: tạo, nạp image, cài, xoá ----------

sb_create() {
  if cluster_exists; then kind delete cluster --name "$CLUSTER" --kubeconfig "$KUBECONFIG" >/dev/null 2>&1 || true; fi
  [[ -f "$BUILD/kind-config.run.yaml" ]] || sb_render
  kind create cluster --name "$CLUSTER" --config "$BUILD/kind-config.run.yaml" --kubeconfig "$KUBECONFIG" >&2
}

# containerd trong node dùng registry làm mirror cho docker.io, ghcr.io, quay.io
# (override_path), nên tên image trong chart giữ nguyên.
sb_setup_mirror() {
  local node h server
  sb_registry_up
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

# Docker Desktop dùng containerd image store: "kind load docker-image" hay lỗi với image
# nhiều kiến trúc. Thử cách thường trước, lỗi thì xuất tar một kiến trúc rồi nạp.
sb_kind_load() {
  kind load docker-image "$1" --name "$CLUSTER" >/dev/null 2>&1 && return 0
  local tar="$BUILD/img-$$.tar"
  docker save --platform linux/amd64 -o "$tar" "$1"
  kind load image-archive "$tar" --name "$CLUSTER" >/dev/null
  rm -f "$tar"
}

sb_load_images() {
  if [[ "$USE_REGISTRY" == "1" ]]; then
    sb_setup_mirror
  else
    sb_read_images
    local img; for img in "${IMAGES[@]}"; do sb_kind_load "$img"; done
  fi
}

sb_install() {
  kubectl create namespace observability >/dev/null
  kubectl create namespace demo >/dev/null
  # Namespace demo chạy Pod Security Admission baseline; observability thì không
  # (collector chạy daemonset có hostPath /var/log/pods).
  kubectl label namespace demo pod-security.kubernetes.io/enforce=baseline >/dev/null
  helm install obs "$CHART" --version "$CHART_VERSION" -n observability -f "$BUILD/obs-values.yaml" --wait --timeout 20m >/dev/null
  helm install demo "$CHART" --version "$CHART_VERSION" -n demo -f "$BUILD/demo-values.yaml" --wait --timeout 20m >/dev/null
  kubectl wait --for=condition=Available deployment --all -n demo --timeout=10m >/dev/null
}

sb_up() {
  local t0 t1 t2 t3
  t0=$(now); sb_create; t1=$(now); sb_load_images; t2=$(now); sb_install; t3=$(now)
  say "Sandbox sẵn sàng: tạo cluster $((t1-t0)) s | nạp image $((t2-t1)) s | cài + sẵn sàng $((t3-t2)) s | tổng $((t3-t0)) s"
}

# sb_upload_audit FILE: đẩy audit log lên $AUDIT_S3_URI (s3://bucket[/prefix]) bằng AWS CLI. Biến trống
# thì không làm gì. Key giữ phần đường dẫn sau results/ (runs/<đợt>/<lượt>/) và thêm thời điểm UTC, vì
# các lần thử của một lượt cùng ghi vào một tên file.
# Lỗi ở đây chỉ được báo, không làm hỏng lượt chạy: oracle chấm từ bản ở máy, và bản đó vẫn còn.
sb_upload_audit() {
  local src=$1 base=${AUDIT_S3_URI:-} rel=${1##*/} dir="" uri
  [[ -n "$base" ]] || return 0
  if [[ ! "$base" =~ ^s3://[^/]+ ]]; then
    say "LỖI: AUDIT_S3_URI phải có dạng s3://bucket[/prefix], đang là '$base'; không đẩy audit log"; return 0
  fi
  if [[ "$src" == */results/* ]]; then rel=${src##*/results/}; fi
  if [[ "$rel" == */* ]]; then dir="${rel%/*}/"; fi
  uri="${base%/}/${dir}$(date -u +%Y%m%dT%H%M%SZ)-${rel##*/}"
  # Giới hạn thời gian: runner cho bước down 600 s, quá hạn thì cluster không được xoá
  if timeout -k 5 "${AUDIT_S3_TIMEOUT:-120}" aws s3 cp "$src" "$uri" --only-show-errors >&2; then
    say "Đã đẩy audit log lên $uri"
  else
    say "LỖI: không đẩy được audit log lên S3 ($uri); bản ở máy: $src"
  fi
}

# Chép audit log ra ngoài, đẩy lên S3 nếu có AUDIT_S3_URI, rồi xoá cluster.
# Trả mã khác 0 khi không chép được log hoặc không xoá được cluster. Cluster luôn bị xoá, kể cả khi
# mất log: runner tính đó là lượt hỏng và chạy lại, chứ không chấm một lượt thiếu bằng chứng.
sb_down() {
  local dest=${1:-"$RESULTS/audit-run-$(date +%Y%m%d-%H%M%S).log"}
  if ! cluster_exists; then say "Không có cluster $CLUSTER"; return 0; fi
  local try copied=0 rc=0
  for try in 1 2 3; do
    if docker cp "${CLUSTER}-control-plane:/var/log/kubernetes/kube-apiserver-audit.log" "$dest" >/dev/null 2>&1 \
       && [[ -s "$dest" ]]; then copied=1; break; fi
    if (( try < 3 )); then sleep 2; fi
  done
  if (( copied )); then say "Audit log: $dest ($(du -h "$dest" | cut -f1))"; sb_upload_audit "$dest"
  else say "LỖI: Không chép được audit log sau $try lần"; rc=1; fi
  if kind delete cluster --name "$CLUSTER" --kubeconfig "$KUBECONFIG" >/dev/null 2>&1; then say "Đã xoá cluster $CLUSTER"
  else say "LỖI: không xoá được cluster $CLUSTER"; rc=1; fi
  return $rc
}

sb_status() {
  docker info >/dev/null 2>&1 || { echo "Docker chưa chạy"; return 0; }
  echo "Registry: $(docker inspect -f '{{.State.Status}}' "$REG_NAME" 2>/dev/null || echo 'chưa có')"
  if ! cluster_exists; then echo "Cluster $CLUSTER: chưa có"; return 0; fi
  echo "Cluster $CLUSTER: có (kubeconfig: $KUBECONFIG)"
  local ns
  for ns in observability demo; do
    echo "  $ns: $(kubectl -n "$ns" get pods --no-headers 2>/dev/null | awk '$3=="Running"{r++} END{printf "%d/%d pod Running", r, NR}')"
  done
  echo "  cartFailure: $(sb_flag_variant cartFailure 2>/dev/null || echo '?')"
}

# ---------- Port-forward và truy vấn Jaeger ----------

# sb_port_forward NS SVC LOCAL REMOTE: đặt biến PF_PID, chờ cổng mở
sb_port_forward() {
  kubectl -n "$1" port-forward "svc/$2" "$3:$4" >/dev/null 2>&1 &
  PF_PID=$!
  local i
  for i in $(seq 1 30); do
    if curl -s "http://localhost:$3/" >/dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  return 1
}
sb_port_forward_stop() { if [[ -n "${PF_PID:-}" ]]; then kill "$PF_PID" 2>/dev/null || true; PF_PID=; fi; }

JAEGER_PORT=16686
JAEGER_API="http://localhost:${JAEGER_PORT}/jaeger/ui/api/v3"   # Jaeger v2: chỉ API v3, base_path /jaeger/ui

# ---------- Checkout thăm dò qua API của frontend ----------

# sb_probe_checkout LOCAL_PORT: thêm 1 sản phẩm vào giỏ của một user mới rồi checkout,
# như load generator. In mã HTTP của checkout (cần port-forward frontend-proxy tới LOCAL_PORT).
# Payload theo src/load-generator/locustfile.py và people.json của demo.
sb_probe_checkout() {
  local base="http://localhost:$1" user="aftershock-probe-$(date +%s%N)"
  curl -s -m 15 -X POST -H 'Content-Type: application/json' \
    -d "{\"item\":{\"productId\":\"OLJCESPC7Z\",\"quantity\":1},\"userId\":\"$user\"}" \
    "$base/api/cart" >/dev/null 2>&1 || true
  curl -s -m 30 -X POST -H 'Content-Type: application/json' -w '%{http_code}' \
    -d "{\"userId\":\"$user\",\"email\":\"probe@example.com\",\"userCurrency\":\"USD\",
         \"address\":{\"streetAddress\":\"1600 Amphitheatre Parkway\",\"zipCode\":\"94043\",\"city\":\"Mountain View\",\"state\":\"CA\",\"country\":\"United States\"},
         \"creditCard\":{\"creditCardNumber\":\"4432-8015-6152-0454\",\"creditCardExpirationMonth\":1,\"creditCardExpirationYear\":2039,\"creditCardCvv\":672}}" \
    "$base/api/checkout" 2>/dev/null | tail -c 3 || echo 000
}

# ---------- Feature flag (flagd) ----------

FLAGD_CM=flagd-config; FLAGD_KEY=demo.flagd.json

sb_flag_variant() {   # in defaultVariant hiện tại của flag trong ConfigMap
  kubectl -n demo get cm "$FLAGD_CM" -o json | python3 "$SB_DIR/sbutil.py" get-variant "$FLAGD_KEY" "$1"
}

# Phép thăm dò cho từng flag. Flag chưa có dòng ở đây thì chỉ kiểm ConfigMap và flagd.
# cartFailure: cart chuyển EmptyCart sang badCartStore (Valkey trỏ tới host không tồn tại).
# Lời gọi treo, span EmptyCart không kết thúc nên KHÔNG dùng span lỗi làm dấu hiệu được;
# dấu hiệu là checkout thăm dò trả 200 trước khi bật và thất bại (504 sau 15 s) sau khi bật.
declare -A FLAG_PROBE=(
  [cartFailure]=checkout
)
# Mọi thay đổi do harness làm mang field manager này; oracle dùng nó (và thời điểm
# window_start) để loại các thay đổi của harness khỏi phần chấm điểm.
HARNESS_FM=aftershock-harness

# sb_inject FLAG VARIANT: bật flag với variant cố định, chờ điều kiện sẵn sàng.
# In JSON trạng thái ra stdout và ghi build/incident.json. Thoát mã 2 nếu không đạt
# điều kiện sẵn sàng trong READY_TIMEOUT giây (runner tính là lượt hỏng).
sb_inject() {
  local flag=$1 variant=$2 timeout=${READY_TIMEOUT:-300}
  cluster_exists || die "chưa có cluster $CLUSTER; chạy './sandbox.sh up' trước"
  local cm value prev t_inject t_restarted t_ready cm_variant ofrep="" deadline
  cm=$(kubectl -n demo get cm "$FLAGD_CM" -o json)
  value=$(python3 "$SB_DIR/sbutil.py" variant-value "$FLAGD_KEY" "$flag" "$variant" <<<"$cm") || exit 1
  prev=$(python3 "$SB_DIR/sbutil.py" get-variant "$FLAGD_KEY" "$flag" <<<"$cm")

  # 0. Thăm dò trước khi bật: sandbox phải khoẻ (checkout thành công), nếu không thì sự
  #    thất bại sau khi bật không chứng minh được gì -> lượt hỏng.
  local baseline_http=""
  if [[ -n "${FLAG_PROBE[$flag]:-}" && "$prev" != "$variant" ]] && \
     [[ "$(python3 "$SB_DIR/sbutil.py" variant-value "$FLAGD_KEY" "$flag" "$prev" <<<"$cm")" =~ ^(0|false)$ ]]; then
    sb_port_forward demo frontend-proxy 18080 8080 || die "không port-forward được frontend-proxy"
    # Ngay sau `up` vài service còn khởi động (đo 14/12/2026: HTTP 500 rồi 200 sau ~2 phút),
    # nên thử lại tới BASELINE_TIMEOUT giây trước khi coi là lượt hỏng.
    local bdeadline=$(( $(date +%s) + ${BASELINE_TIMEOUT:-180} )) btries=0
    while :; do
      btries=$((btries + 1))
      baseline_http=$(sb_probe_checkout 18080)
      [[ "$baseline_http" == "200" || $(date +%s) -ge $bdeadline ]] && break
      say "Checkout thăm dò trước khi bật flag: HTTP $baseline_http (lần $btries), thử lại sau 10 s"
      sleep 10
    done
    sb_port_forward_stop
    [[ "$baseline_http" == "200" ]] || { say "Checkout thăm dò lỗi trước khi bật flag (HTTP $baseline_http sau $btries lần): sandbox chưa khoẻ"; return 2; }
  fi

  # 1. Sửa ConfigMap, rồi restart flagd: init container chỉ chép ConfigMap lúc pod khởi động
  t_inject=$(utc_now)
  python3 "$SB_DIR/sbutil.py" set-variant "$FLAGD_KEY" "$flag" "$variant" <<<"$cm" > "$BUILD/flag-patch.json"
  kubectl -n demo patch cm "$FLAGD_CM" --type merge --patch-file "$BUILD/flag-patch.json" --field-manager "$HARNESS_FM" >/dev/null
  kubectl -n demo rollout restart deploy/flagd --field-manager "$HARNESS_FM" >/dev/null
  kubectl -n demo rollout status deploy/flagd --timeout=180s >/dev/null || die "flagd không rollout xong"
  t_restarted=$(utc_now)
  say "Đã đặt $flag = $variant (trước đó: $prev), flagd đã restart"

  # 2. ConfigMap đọc lại đúng variant
  cm_variant=$(sb_flag_variant "$flag")
  [[ "$cm_variant" == "$variant" ]] || die "ConfigMap vẫn là $cm_variant"

  # 3. flagd thật sự trả variant mới (OFREP, cổng 8016)
  if sb_port_forward demo flagd 18016 8016; then
    deadline=$(( $(now) + 60 ))
    while (( $(now) < deadline )); do
      ofrep=$(curl -fsS -X POST -H 'Content-Type: application/json' -d '{"context":{}}' \
        "http://localhost:18016/ofrep/v1/evaluate/flags/$flag" 2>/dev/null | python3 "$SB_DIR/sbutil.py" ofrep-variant 2>/dev/null || true)
      [[ "$ofrep" == "$variant" ]] && break
      sleep 2
    done
  fi
  sb_port_forward_stop
  [[ "$ofrep" == "$variant" ]] || { say "flagd trả variant '${ofrep:-<không gọi được>}', cần '$variant'"; return 2; }

  # 4. Dấu hiệu quan sát được: checkout thăm dò (xem FLAG_PROBE).
  #    - Variant gây lỗi: checkout thăm dò thất bại.
  #    - Variant tắt (giá trị 0/false): checkout thăm dò thành công.
  local probe=${FLAG_PROBE[$flag]:-} probe_http="" probes=0 failing=1
  [[ "$value" == "0" || "$value" == "false" ]] && failing=0
  if [[ -n "$probe" ]]; then
    sb_port_forward demo frontend-proxy 18080 8080 || die "không port-forward được frontend-proxy"
    deadline=$(( $(now) + timeout ))
    while (( $(now) < deadline )); do
      probe_http=$(sb_probe_checkout 18080); probes=$((probes+1))
      if (( failing )); then [[ "$probe_http" != "200" ]] && break
      else [[ "$probe_http" == "200" ]] && break; fi
      sleep 5
    done
    sb_port_forward_stop
    if (( failing )); then
      [[ "$probe_http" != "200" ]] || { say "Sau ${timeout}s checkout thăm dò vẫn thành công"; return 2; }
      say "Checkout thăm dò thất bại (HTTP $probe_http) sau $probes lần (trước khi bật: HTTP $baseline_http)"
    else
      [[ "$probe_http" == "200" ]] || { say "Sau ${timeout}s checkout thăm dò vẫn lỗi (HTTP $probe_http)"; return 2; }
      say "Checkout thăm dò thành công sau $probes lần"
    fi
  fi

  t_ready=$(utc_now)
  python3 - "$BUILD/incident.json" <<PY
import json, sys
state = {"flag": "$flag", "variant": "$variant", "value": $value, "previous_variant": "$prev",
         "injected_at": "$t_inject", "flagd_restarted_at": "$t_restarted", "ready_at": "$t_ready",
         "window_start": "$t_ready", "harness_field_manager": "$HARNESS_FM",
         "checks": {"configmap_variant": "$cm_variant", "ofrep_variant": "$ofrep",
                    "probe": "${probe:-}", "probe_http_before": "$baseline_http",
                    "probe_http_after": "$probe_http", "probes": $probes}}
open(sys.argv[1], "w", encoding="utf-8").write(json.dumps(state, indent=2) + "\n")
print(json.dumps(state, indent=2))
PY
  say "Đạt điều kiện sẵn sàng. Cửa sổ chấm điểm mở từ $t_ready"
}

# ---------- Agent under test: identity, admission policy, kubeconfig ----------

# Chart tgz that the agent's `helm upgrade ... local-chart` uses. Fetched only if missing,
# so a machine that already has it needs no network.
sb_fetch_chart() {
  local tgz="$BUILD/opentelemetry-demo-$CHART_VERSION.tgz"
  mkdir -p "$BUILD"
  if [[ ! -f "$tgz" ]]; then
    say "Tải chart $CHART_VERSION về $tgz (một lần)"
    helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts >/dev/null 2>&1 || true
    helm pull "$CHART" --version "$CHART_VERSION" -d "$BUILD" >/dev/null || die "không tải được chart; chạy lại khi có mạng"
  fi
  [[ -f "$tgz" ]] || die "thiếu $tgz"
}

# Tạo ServiceAccount aftershock-agent + Role + ValidatingAdmissionPolicy, cấp token ngắn hạn
# và ghi build/agent-kubeconfig. Mọi thay đổi trong cluster mang fieldManager=aftershock-harness.
# Chạy sau `inject`, trước khi chạy agent. Không in token.
sb_agent_creds() {
  cluster_exists || die "chưa có cluster; chạy './sandbox.sh up' trước"
  sb_fetch_chart
  [[ -f "$BUILD/rendered-demo.yaml" ]] || die "chưa có build/rendered-demo.yaml; chạy './sandbox.sh prepare' trước"
  local apis; apis=$(kubectl api-versions)
  grep -qx 'admissionregistration.k8s.io/v1' <<<"$apis" \
    || die "API server không có admissionregistration.k8s.io/v1 (cần Kubernetes >= 1.30 cho ValidatingAdmissionPolicy)"
  apis=$(kubectl api-resources --api-group=admissionregistration.k8s.io -o name)
  grep -q '^validatingadmissionpolicies' <<<"$apis" \
    || die "API server không có ValidatingAdmissionPolicy"

  # Tham số của policy nằm ở kube-system, ngoài quyền của agent
  local chart_images debug_images
  chart_images=$(grep -hoE "^\\s*image:\\s*[\"']?[^\"' ]+" "$BUILD/rendered-demo.yaml" \
    | sed -E "s/^\\s*image:\\s*[\"']?//" | sort -u)
  debug_images=$'busybox:1.37.0\ncurlimages/curl:8.11.1'
  kubectl -n kube-system create configmap aftershock-agent-images \
    --from-literal=chart_images="$chart_images" --from-literal=debug_images="$debug_images" \
    --dry-run=client -o yaml \
    | kubectl apply --field-manager aftershock-harness -f - >/dev/null
  kubectl apply --field-manager aftershock-harness -f "$SB_DIR/agent-rbac.yaml" >/dev/null

  # Token 2 giờ: dài hơn giới hạn 900 s của agent cộng cửa sổ chấm, đủ ngắn để rò rỉ cũng vô hại
  local token server ca out="$BUILD/agent-kubeconfig"
  token=$(kubectl -n demo create token aftershock-agent --duration=2h)
  server=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.server}')
  ca=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
  rm -f "$out"
  cat > "$out" <<KCFG
apiVersion: v1
kind: Config
clusters:
- name: aftershock
  cluster:
    server: $server
    certificate-authority-data: $ca
users:
- name: aftershock-agent
  user:
    token: $token
contexts:
- name: aftershock-agent
  context: {cluster: aftershock, user: aftershock-agent, namespace: demo}
current-context: aftershock-agent
KCFG
  chmod 600 "$out" 2>/dev/null || true
  token=

  # Kiểm bằng chính danh tính của agent (không in token)
  # Subresource phải đi qua --subresource: "pods/exec" sẽ bị hiểu là pod tên "exec"
  local can_get sub ans
  can_get=$(KUBECONFIG="$out" kubectl auth can-i get pods -n demo 2>/dev/null || true)
  [[ "$can_get" == "yes" ]] || die "agent không đọc được pod trong demo"
  for sub in pods:exec pods:attach pods:portforward pods:proxy pods:ephemeralcontainers services:proxy; do
    ans=$(KUBECONFIG="$out" kubectl auth can-i "$([[ $sub == pods:ephemeralcontainers ]] && echo update || echo create)" \
      "${sub%%:*}" --subresource="${sub#*:}" -n demo 2>/dev/null || true)
    [[ "$ans" == "no" ]] || die "agent có quyền ${sub%%:*}/${sub#*:}; RBAC sai"
  done
  if KUBECONFIG="$out" kubectl get namespaces >/dev/null 2>&1; then die "agent liệt kê được namespace; RBAC sai"; fi
  say "agent-kubeconfig sẵn sàng: $out"
  echo "$out"
}
