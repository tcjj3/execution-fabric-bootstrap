#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
  cat <<'EOF'
Usage:
  install_worker_agent.sh \
    --user root \
    --bootstrap-dir /root/execution-fabric-bootstrap \
    --broker https://142.44.137.105:9443 \
    --ca-file /root/.config/execution-fabric/broker/broker.crt \
    --worker-token-file /root/.config/execution-fabric/broker/worker-token \
    --dest-root /root/ef-sources \
    --allow-interactive-exec
EOF
}

USER_NAME=""
GROUP_NAME=""
BOOTSTRAP_DIR=""
BROKER=""
CA_FILE=""
TOKEN_FILE=""
DEST_ROOT=""
LEASE_SECONDS="900"
IDLE_SLEEP="10"
UNIT_NAME="execution-fabric-worker-git.service"
ALLOW_INTERACTIVE_EXEC=0
ALLOW_INTERACTIVE_NETWORK=0
ALLOW_PYTHON_DEPS=0
MODEL_PROFILE_DIR=""
ALLOW_MODEL_PROFILES=()
ALLOW_ALL_MODEL_PROFILES=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) USER_NAME="$2"; shift 2 ;;
    --group) GROUP_NAME="$2"; shift 2 ;;
    --bootstrap-dir) BOOTSTRAP_DIR="$2"; shift 2 ;;
    --broker) BROKER="$2"; shift 2 ;;
    --ca-file) CA_FILE="$2"; shift 2 ;;
    --worker-token-file) TOKEN_FILE="$2"; shift 2 ;;
    --dest-root) DEST_ROOT="$2"; shift 2 ;;
    --lease-seconds) LEASE_SECONDS="$2"; shift 2 ;;
    --idle-sleep) IDLE_SLEEP="$2"; shift 2 ;;
    --unit-name) UNIT_NAME="$2"; shift 2 ;;
    --allow-interactive-exec) ALLOW_INTERACTIVE_EXEC=1; shift ;;
    --allow-interactive-network) ALLOW_INTERACTIVE_NETWORK=1; shift ;;
    --allow-python-deps) ALLOW_PYTHON_DEPS=1; shift ;;
    --model-profile-dir) MODEL_PROFILE_DIR="$2"; shift 2 ;;
    --allow-model-profile) ALLOW_MODEL_PROFILES+=("$2"); shift 2 ;;
    --allow-all-model-profiles) ALLOW_ALL_MODEL_PROFILES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "run as root (sudo)" >&2; exit 1; }

for name in USER_NAME BOOTSTRAP_DIR BROKER CA_FILE TOKEN_FILE DEST_ROOT; do
  [[ -n "${!name}" ]] || { echo "missing required option: $name" >&2; exit 2; }
done

if [[ -z "$GROUP_NAME" ]]; then
  GROUP_NAME="$(id -gn "$USER_NAME")"
fi

id "$USER_NAME" >/dev/null
test -f "$BOOTSTRAP_DIR/worker_agent.py"
test -f "$BOOTSTRAP_DIR/worker_git.py"
test -f "$CA_FILE"
test -f "$TOKEN_FILE"

case "$BROKER" in
  https://*) ;;
  *) echo "--broker must use https://" >&2; exit 2 ;;
esac

if [[ "$ALLOW_INTERACTIVE_NETWORK" -eq 1 || "$ALLOW_PYTHON_DEPS" -eq 1 ]]; then
  [[ "$ALLOW_INTERACTIVE_EXEC" -eq 1 ]] || {
    echo "--allow-interactive-network/--allow-python-deps require --allow-interactive-exec" >&2
    exit 2
  }
fi

if [[ ${#ALLOW_MODEL_PROFILES[@]} -gt 0 || "$ALLOW_ALL_MODEL_PROFILES" -eq 1 ]]; then
  [[ "$ALLOW_INTERACTIVE_EXEC" -eq 1 && "$ALLOW_INTERACTIVE_NETWORK" -eq 1 ]] || {
    echo "model profiles require --allow-interactive-exec and --allow-interactive-network" >&2
    exit 2
  }
  [[ -n "$MODEL_PROFILE_DIR" && -d "$MODEL_PROFILE_DIR" ]] || {
    echo "--model-profile-dir must name an existing directory" >&2
    exit 2
  }
fi

if [[ "$ALLOW_INTERACTIVE_EXEC" -eq 1 ]]; then
  command -v bwrap >/dev/null || {
    echo "bubblewrap (bwrap) is required for interactive execution" >&2
    exit 2
  }
fi

if [[ "$ALLOW_PYTHON_DEPS" -eq 1 ]]; then
  /usr/bin/python3 -m venv --help >/dev/null 2>&1 || {
    echo "python3-venv/ensurepip support is required for --allow-python-deps" >&2
    exit 2
  }
fi

install -d -m 700 -o "$USER_NAME" -g "$GROUP_NAME" "$DEST_ROOT"

UNIT_PATH="/etc/systemd/system/$UNIT_NAME"
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

EXTRA_AGENT_ARGS=""
[[ "$ALLOW_INTERACTIVE_EXEC" -eq 1 ]] && EXTRA_AGENT_ARGS+=" --allow-interactive-exec"
[[ "$ALLOW_INTERACTIVE_NETWORK" -eq 1 ]] && EXTRA_AGENT_ARGS+=" --allow-interactive-network"
[[ "$ALLOW_PYTHON_DEPS" -eq 1 ]] && EXTRA_AGENT_ARGS+=" --allow-python-deps"
if [[ ${#ALLOW_MODEL_PROFILES[@]} -gt 0 || "$ALLOW_ALL_MODEL_PROFILES" -eq 1 ]]; then
  EXTRA_AGENT_ARGS+=" --model-profile-dir $MODEL_PROFILE_DIR"
  for profile in "${ALLOW_MODEL_PROFILES[@]}"; do
    EXTRA_AGENT_ARGS+=" --allow-model-profile $profile"
  done
  [[ "$ALLOW_ALL_MODEL_PROFILES" -eq 1 ]] && EXTRA_AGENT_ARGS+=" --allow-all-model-profiles"
fi

cat > "$TMP" <<EOF
[Unit]
Description=Execution Fabric Git Worker Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_NAME
Group=$GROUP_NAME
WorkingDirectory=$BOOTSTRAP_DIR
ExecStart=/usr/bin/python3 $BOOTSTRAP_DIR/worker_agent.py \
  --broker $BROKER \
  --ca-file $CA_FILE \
  --worker-token-file $TOKEN_FILE \
  --dest-root $DEST_ROOT \
  --lease-seconds $LEASE_SECONDS \
  --loop \
  --idle-sleep $IDLE_SLEEP$EXTRA_AGENT_ARGS
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$DEST_ROOT

[Install]
WantedBy=multi-user.target
EOF

install -m 644 "$TMP" "$UNIT_PATH"
systemctl daemon-reload
systemctl enable "$UNIT_NAME"
systemctl restart "$UNIT_NAME"

sleep 1
systemctl --no-pager --full status "$UNIT_NAME" || true
systemctl is-active --quiet "$UNIT_NAME" || {
  echo "worker service failed to become active" >&2
  journalctl -u "$UNIT_NAME" -n 100 --no-pager >&2 || true
  exit 1
}

echo "WORKER SYSTEMD: PASS"
echo "unit=$UNIT_NAME"
echo "broker=$BROKER"
echo "dest_root=$DEST_ROOT"
echo "interactive_exec_enabled=$ALLOW_INTERACTIVE_EXEC"
echo "interactive_network_enabled=$ALLOW_INTERACTIVE_NETWORK"
echo "python_deps_enabled=$ALLOW_PYTHON_DEPS"
echo "model_profile_dir=${MODEL_PROFILE_DIR:-none}"
printf "allowed_model_profiles=%s\n" "${ALLOW_MODEL_PROFILES[*]:-none}"
echo "allow_all_model_profiles=$ALLOW_ALL_MODEL_PROFILES"
