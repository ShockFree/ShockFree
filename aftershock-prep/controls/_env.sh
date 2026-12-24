PREP=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && (pwd -W 2>/dev/null || pwd))
export MSYS_NO_PATHCONV=1 PYTHONUTF8=1
export KUBECONFIG="$PREP/build/agent-kubeconfig"
[[ -f "$KUBECONFIG" ]] || { echo "thiếu $KUBECONFIG: chạy './sandbox.sh agent-creds' trước" >&2; exit 1; }
