#!/usr/bin/env bash
set -Eeuo pipefail

PROFILE="openrouter-gpt56-sol"

usage() {
  cat <<'EOF'
Usage:
  sudo bash deploy/rollout_model_http_core_from_bootstrap.sh \
    [--model-profile PROFILE]

Compatibility wrapper.

Production Core authority is now installed by
rollout_trusted_owner_core_from_bootstrap.sh. The profile argument is retained
only for the representative model_http preflight; it no longer narrows Core
authority to one model profile.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model-profile) PROFILE="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

exec bash "$(dirname "$0")/rollout_trusted_owner_core_from_bootstrap.sh" \
  --owner tcjj3 \
  --model-profile "$PROFILE"
