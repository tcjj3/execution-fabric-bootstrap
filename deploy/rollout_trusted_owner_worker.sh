#!/usr/bin/env bash
set -Eeuo pipefail

WORKER_USER="debian"
BOOTSTRAP="/home/debian/ai-workspaces/.execution-fabric-bootstrap"
BROKER="https://142.44.137.105:9443"
CA_FILE="/home/debian/.config/execution-fabric/broker/broker.crt"
TOKEN_FILE="/home/debian/.config/execution-fabric/broker/worker-token"
DEST_ROOT="/home/debian/ai-workspaces"
PROFILE_DIR="/home/debian/.config/execution-fabric/model-profiles"

usage() {
  cat <<'EOF'
Usage:
  sudo bash deploy/rollout_trusted_owner_worker.sh

Upgrade an existing tcjj3 production worker to persistent trusted-owner
execution authority without reading, replacing, or re-entering any model API
key.

The worker keeps:
- exact resource enrollment/authentication;
- Bubblewrap execution;
- network/requirements explicit service capability;
- server-owned model profile files and their 0400/0600 checks.

It enables:
- interactive execution;
- interactive network;
- Python requirements;
- any valid model profile already present (or later added) in PROFILE_DIR.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "run as root (sudo)" >&2; exit 1; }

for path in "$BOOTSTRAP" "$CA_FILE" "$TOKEN_FILE" "$PROFILE_DIR"; do
  [[ -e "$path" ]] || { echo "missing required production path: $path" >&2; exit 2; }
done

echo "[1/4] Refresh public worker bootstrap"
runuser -u "$WORKER_USER" -- git -C "$BOOTSTRAP" pull --ff-only
WORKER_SHA="$(git -C "$BOOTSTRAP" rev-parse HEAD)"
echo "WORKER_SHA=$WORKER_SHA"

echo "[2/4] Reinstall worker with persistent wide execution authority"
bash "$BOOTSTRAP/deploy/install_worker_agent.sh" \
  --user "$WORKER_USER" \
  --bootstrap-dir "$BOOTSTRAP" \
  --broker "$BROKER" \
  --ca-file "$CA_FILE" \
  --worker-token-file "$TOKEN_FILE" \
  --dest-root "$DEST_ROOT" \
  --allow-interactive-exec \
  --allow-interactive-network \
  --allow-python-deps \
  --model-profile-dir "$PROFILE_DIR" \
  --allow-all-model-profiles

echo "[3/4] Verify service authority"
systemctl is-active --quiet execution-fabric-worker-git.service
UNIT="$(systemctl cat execution-fabric-worker-git.service)"

for expected in \
  "--allow-interactive-exec" \
  "--allow-interactive-network" \
  "--allow-python-deps" \
  "--model-profile-dir $PROFILE_DIR" \
  "--allow-all-model-profiles"
do
  grep -F -- "$expected" <<<"$UNIT" >/dev/null || {
    echo "missing expected worker authority: $expected" >&2
    exit 3
  }
done

echo "[4/4] Verify profile directory is private and profiles remain protected"
MODE="$(stat -c '%a' "$PROFILE_DIR")"
[[ "$MODE" == "700" ]] || {
  echo "profile directory must be mode 700, got: $MODE" >&2
  exit 3
}

shopt -s nullglob
profiles=("$PROFILE_DIR"/*.json)
for profile in "${profiles[@]}"; do
  [[ ! -L "$profile" ]] || {
    echo "model profile must not be a symlink: $profile" >&2
    exit 3
  }
  OWNER="$(stat -c '%U' "$profile")"
  MODE="$(stat -c '%a' "$profile")"
  [[ "$OWNER" == "$WORKER_USER" ]] || {
    echo "model profile owner mismatch: $profile owner=$OWNER" >&2
    exit 3
  }
  [[ "$MODE" == "600" || "$MODE" == "400" ]] || {
    echo "model profile permissions must be 0400/0600: $profile mode=$MODE" >&2
    exit 3
  }
done

echo "TRUSTED OWNER WORKER ROLLOUT: PASS"
echo "worker_sha=$WORKER_SHA"
echo "resource_scope=this-enrolled-worker"
echo "model_profile_scope=all-valid-server-owned-profiles"
echo "profile_count=${#profiles[@]}"
echo "api_key_reentry=not_required"
