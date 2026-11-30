#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
  cat <<'EOF'
Usage:
  install_worker_from_handoff.sh \
    --archive /root/racknerd-f6a64b.tar.gz \
    --broker https://142.44.137.105:9443 \
    --user root \
    --bootstrap-dir /root/execution-fabric-bootstrap \
    --dest-root /root/ef-sources
EOF
}

ARCHIVE=""
BROKER=""
USER_NAME=""
BOOTSTRAP_DIR=""
DEST_ROOT=""
CONFIG_DIR=""
UNIT_NAME="execution-fabric-worker-git.service"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --archive) ARCHIVE="$2"; shift 2 ;;
    --broker) BROKER="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --bootstrap-dir) BOOTSTRAP_DIR="$2"; shift 2 ;;
    --dest-root) DEST_ROOT="$2"; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --unit-name) UNIT_NAME="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }

for name in ARCHIVE BROKER USER_NAME BOOTSTRAP_DIR DEST_ROOT; do
  [[ -n "${!name}" ]] || { echo "missing required option: $name" >&2; exit 2; }
done

case "$BROKER" in
  https://*) ;;
  *) echo "--broker must use https://" >&2; exit 2 ;;
esac

test -f "$ARCHIVE"
test -f "$BOOTSTRAP_DIR/deploy/install_worker_agent.sh"

if [[ -z "$CONFIG_DIR" ]]; then
  HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
  [[ -n "$HOME_DIR" ]] || { echo "cannot determine home for $USER_NAME" >&2; exit 1; }
  CONFIG_DIR="$HOME_DIR/.config/execution-fabric/broker"
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

tar -xzf "$ARCHIVE" -C "$TMP"

TOKEN="$(find "$TMP" -type f -name worker-token -print -quit)"
CERT="$(find "$TMP" -type f -name broker.crt -print -quit)"

[[ -n "$TOKEN" && -f "$TOKEN" ]] || { echo "handoff archive lacks worker-token" >&2; exit 1; }
[[ -n "$CERT" && -f "$CERT" ]] || { echo "handoff archive lacks broker.crt" >&2; exit 1; }

GROUP_NAME="$(id -gn "$USER_NAME")"

install -d -m 700 -o "$USER_NAME" -g "$GROUP_NAME" "$CONFIG_DIR"
install -m 600 -o "$USER_NAME" -g "$GROUP_NAME" "$TOKEN" "$CONFIG_DIR/worker-token"
install -m 644 -o "$USER_NAME" -g "$GROUP_NAME" "$CERT" "$CONFIG_DIR/broker.crt"

bash "$BOOTSTRAP_DIR/deploy/install_worker_agent.sh"   --user "$USER_NAME"   --bootstrap-dir "$BOOTSTRAP_DIR"   --broker "$BROKER"   --ca-file "$CONFIG_DIR/broker.crt"   --worker-token-file "$CONFIG_DIR/worker-token"   --dest-root "$DEST_ROOT"   --unit-name "$UNIT_NAME"

echo "WORKER HANDOFF INSTALL: PASS"
echo "config_dir=$CONFIG_DIR"
echo "unit=$UNIT_NAME"
