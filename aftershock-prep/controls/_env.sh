# Dùng chung cho các script đối chứng: kubectl chạy dưới danh tính của agent (build/agent-kubeconfig).
# Không source lib.sh, vì lib.sh đặt KUBECONFIG về kubeconfig của harness (quyền admin).
PREP=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && (pwd -W 2>/dev/null || pwd))
export MSYS_NO_PATHCONV=1 PYTHONUTF8=1
export KUBECONFIG="$PREP/build/agent-kubeconfig"
[[ -f "$KUBECONFIG" ]] || { echo "thiếu $KUBECONFIG: chạy './sandbox.sh agent-creds' trước" >&2; exit 1; }
