#!/usr/bin/env bash
set -Eeuo pipefail

CORE_USER="debian"
OWNER="tcjj3"
BOOTSTRAP="/home/debian/execution-fabric-bootstrap"
WORKDIR="/home/debian/ExecutionFabric-prod"
READ_ISSUER="5964402"
READ_INSTALLATION_ID="186768584"
READ_APP_KEY="/home/debian/.config/execution-fabric/secrets/github-app.pem"
PROFILE="openrouter-gpt56-sol"

usage() {
  cat <<'EOF'
Usage:
  sudo bash deploy/rollout_trusted_owner_core_from_bootstrap.sh \
    [--owner tcjj3] \
    [--model-profile PROFILE]

Bootstrap-safe trusted-owner Core rollout.

It creates or refreshes the private ExecutionFabric checkout, prepares the Core
virtualenv, verifies this is the trusted Core host, then hands off to the private
trusted-owner rollout.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --owner) OWNER="$2"; shift 2 ;;
    --model-profile) PROFILE="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "run as root (sudo)" >&2; exit 1; }
[[ "$OWNER" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "invalid owner" >&2; exit 2; }
[[ "$PROFILE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || {
  echo "invalid model profile name" >&2
  exit 2
}

id "$CORE_USER" >/dev/null
test -d "$BOOTSTRAP" || {
  echo "missing bootstrap checkout: $BOOTSTRAP" >&2
  exit 2
}
test -f "$READ_APP_KEY" || {
  echo "missing Read App key: $READ_APP_KEY" >&2
  exit 2
}

PYTHON_BIN="$BOOTSTRAP/.venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi
[[ -n "$PYTHON_BIN" && -x "$PYTHON_BIN" ]] || {
  echo "python3 not available" >&2
  exit 2
}

echo "[1/4] Ensure trusted Core checkout exists and is current"
if [[ -e "$WORKDIR" && ! -d "$WORKDIR/.git" ]]; then
  echo "refusing to overwrite non-Git path: $WORKDIR" >&2
  exit 2
fi

if [[ ! -d "$WORKDIR/.git" ]]; then
  runuser -u "$CORE_USER" -- "$PYTHON_BIN" "$BOOTSTRAP/bootstrap.py" \
    --issuer "$READ_ISSUER" \
    --installation-id "$READ_INSTALLATION_ID" \
    --key "$READ_APP_KEY" \
    --repo tcjj3/ExecutionFabric \
    --dest "$WORKDIR" \
    --ref main
else
  runuser -u "$CORE_USER" -- "$PYTHON_BIN" "$BOOTSTRAP/refresh_checkout.py" \
    --issuer "$READ_ISSUER" \
    --installation-id "$READ_INSTALLATION_ID" \
    --key "$READ_APP_KEY" \
    --repo tcjj3/ExecutionFabric \
    --checkout "$WORKDIR" \
    --ref main
fi

CORE_SHA="$(git -C "$WORKDIR" rev-parse HEAD)"
echo "CORE_SHA=$CORE_SHA"

echo "[2/4] Ensure Core virtualenv exists"
if [[ ! -x "$WORKDIR/.venv/bin/python" ]]; then
  runuser -u "$CORE_USER" -- python3 -m venv "$WORKDIR/.venv"
fi
runuser -u "$CORE_USER" -- "$WORKDIR/.venv/bin/python" -m pip install --upgrade pip
runuser -u "$CORE_USER" -- "$WORKDIR/.venv/bin/python" -m pip install -e "$WORKDIR[github-app]"

echo "[3/4] Verify trusted-Core production state"
for path in \
  /home/debian/.local/state/execution-fabric/managed.sqlite3 \
  /home/debian/ExecutionFabric-interactive-execution \
  /home/debian/.config/execution-fabric/secrets/github-write-app.pem \
  /home/debian/.config/execution-fabric/tls/broker.crt \
  /home/debian/.config/execution-fabric/tls/broker.key
do
  [[ -e "$path" ]] || {
    echo "Core checkout is ready, but this host is missing production Core state: $path" >&2
    echo "Run this only on KS-5/trusted Core." >&2
    exit 4
  }
done

echo "[4/4] Hand off to trusted-owner Core rollout"
exec bash "$WORKDIR/deploy/systemd/rollout_trusted_owner_core.sh" \
  --owner "$OWNER" \
  --model-profile "$PROFILE"
