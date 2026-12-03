#!/usr/bin/env bash
set -Eeuo pipefail

CORE_USER="debian"
BOOTSTRAP="/home/debian/execution-fabric-bootstrap"
WORKDIR="/home/debian/ExecutionFabric-prod"
READ_ISSUER="5964402"
READ_INSTALLATION_ID="186768584"
READ_APP_KEY="/home/debian/.config/execution-fabric/secrets/github-app.pem"
PROFILE="openwebui-primary"
ADDITIONAL_MODEL_PROFILES=()

usage() {
  cat <<'EOF'
Usage:
  sudo bash deploy/rollout_model_http_core_from_bootstrap.sh \
    [--model-profile PROFILE] \\
    [--additional-model-profile PROFILE ...]

This wrapper is safe for both:
- first Core checkout bootstrap; and
- later Core fast-forward refreshes.

For direct OpenRouter MBL:
  --model-profile openrouter-gpt56-sol
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model-profile) PROFILE="$2"; shift 2 ;;
    --additional-model-profile) ADDITIONAL_MODEL_PROFILES+=("$2"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "run as root (sudo)" >&2; exit 1; }
[[ "$PROFILE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || {
  echo "invalid model profile name" >&2
  exit 2
}
for profile in "${ADDITIONAL_MODEL_PROFILES[@]}"; do
  [[ "$profile" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || {
    echo "invalid --additional-model-profile value: $profile" >&2
    exit 2
  }
done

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

echo "[3/4] Verify this host has Core production state"
for path in \
  /home/debian/.local/state/execution-fabric/managed.sqlite3 \
  /home/debian/ExecutionFabric-interactive-execution
do
  [[ -e "$path" ]] || {
    echo "Core checkout is ready, but this host is missing production Core state: $path" >&2
    echo "If this is not KS-5/trusted Core, run the Core rollout on the trusted Core host instead." >&2
    exit 4
  }
done

echo "[4/4] Hand off to validated Core rollout"
ROLLOUT_ARGS=(
  bash "$WORKDIR/deploy/systemd/rollout_model_http_core.sh"
  --model-profile "$PROFILE"
)
for profile in "${ADDITIONAL_MODEL_PROFILES[@]}"; do
  ROLLOUT_ARGS+=(--additional-model-profile "$profile")
done
exec "${ROLLOUT_ARGS[@]}"
