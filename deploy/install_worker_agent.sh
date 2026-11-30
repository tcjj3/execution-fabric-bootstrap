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
    --dest-root /root/ef-sources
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

install -d -m 700 -o "$USER_NAME" -g "$GROUP_NAME" "$DEST_ROOT"

UNIT_PATH="/etc/systemd/system/$UNIT_NAME"
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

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
  --idle-sleep $IDLE_SLEEP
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
