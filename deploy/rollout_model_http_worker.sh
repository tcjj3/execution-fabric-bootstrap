#!/usr/bin/env bash
set -Eeuo pipefail

WORKER_USER="debian"
BOOTSTRAP="/home/debian/ai-workspaces/.execution-fabric-bootstrap"
BROKER="https://142.44.137.105:9443"
CA_FILE="/home/debian/.config/execution-fabric/broker/broker.crt"
TOKEN_FILE="/home/debian/.config/execution-fabric/broker/worker-token"
DEST_ROOT="/home/debian/ai-workspaces"
PROFILE_DIR="/home/debian/.config/execution-fabric/model-profiles"
PROFILE="openwebui-primary"
ENDPOINT="http://127.0.0.1:3000/api/chat/completions"
MODELS_ENDPOINT="http://127.0.0.1:3000/api/models"
MODEL=""
API_STYLE="openai_chat"
PROVIDER=""
REUSE_KEY_FROM_PROFILE=""
ADDITIONAL_MODEL_PROFILES=()

usage() {
  cat <<'EOF'
Usage:
  sudo bash deploy/rollout_model_http_worker.sh \
    [--profile PROFILE] \
    [--endpoint CHAT_COMPLETIONS_URL] \
    [--models-endpoint MODELS_URL] \
    [--model MODEL_ID] \\
    [--api-style openai_chat|anthropic_messages] \\
    [--provider OPENROUTER_PROVIDER] \\
    [--reuse-key-from-profile PROFILE] \\
    [--additional-model-profile PROFILE ...]

Defaults preserve the local Open WebUI profile:
  profile=openwebui-primary
  endpoint=http://127.0.0.1:3000/api/chat/completions
  models-endpoint=http://127.0.0.1:3000/api/models

For direct OpenRouter:
  --profile openrouter-gpt56-sol
  --endpoint https://openrouter.ai/api/v1/chat/completions
  --models-endpoint https://openrouter.ai/api/v1/models
  --model openai/gpt-5.6-sol

For a provider-pinned Anthropic Messages fossil lane:
  --profile openrouter-sonnet45-anthropic
  --endpoint https://openrouter.ai/api/v1/messages
  --models-endpoint https://openrouter.ai/api/v1/models
  --model anthropic/claude-sonnet-4.5
  --api-style anthropic_messages
  --provider anthropic

To create another lane with the same server-owned secret without retyping it:
  --reuse-key-from-profile openrouter-sonnet45-anthropic

Use --additional-model-profile to keep existing lanes authorized while adding a new one.

The model API key is read securely from the terminal; it is never accepted as a
command-line argument and is never written to GitHub/mailbox logs.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --endpoint) ENDPOINT="$2"; shift 2 ;;
    --models-endpoint) MODELS_ENDPOINT="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --api-style) API_STYLE="$2"; shift 2 ;;
    --provider) PROVIDER="$2"; shift 2 ;;
    --reuse-key-from-profile) REUSE_KEY_FROM_PROFILE="$2"; shift 2 ;;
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
if [[ -n "$REUSE_KEY_FROM_PROFILE" ]]; then
  [[ "$REUSE_KEY_FROM_PROFILE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || {
    echo "invalid --reuse-key-from-profile value" >&2
    exit 2
  }
fi
for profile in "${ADDITIONAL_MODEL_PROFILES[@]}"; do
  [[ "$profile" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || {
    echo "invalid --additional-model-profile value: $profile" >&2
    exit 2
  }
done
case "$ENDPOINT" in
  http://*|https://*) ;;
  *) echo "--endpoint must use http(s)" >&2; exit 2 ;;
esac
[[ "$API_STYLE" == "openai_chat" || "$API_STYLE" == "anthropic_messages" ]] || {
  echo "--api-style must be openai_chat or anthropic_messages" >&2
  exit 2
}
[[ -z "$PROVIDER" || "$PROVIDER" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || {
  echo "invalid --provider value" >&2
  exit 2
}
case "$MODELS_ENDPOINT" in
  http://*|https://*) ;;
  *) echo "--models-endpoint must use http(s)" >&2; exit 2 ;;
esac

id "$WORKER_USER" >/dev/null
for path in "$BOOTSTRAP" "$CA_FILE" "$TOKEN_FILE"; do
  [[ -e "$path" ]] || { echo "missing required production path: $path" >&2; exit 2; }
done

echo "[1/6] Refresh public worker bootstrap"
runuser -u "$WORKER_USER" -- git -C "$BOOTSTRAP" pull --ff-only
WORKER_SHA="$(git -C "$BOOTSTRAP" rev-parse HEAD)"
echo "WORKER_SHA=$WORKER_SHA"

if [[ -n "$REUSE_KEY_FROM_PROFILE" ]]; then
  echo "[2/6] Reuse model API key from server-owned profile"
  SOURCE_PROFILE="$PROFILE_DIR/$REUSE_KEY_FROM_PROFILE.json"
  [[ -f "$SOURCE_PROFILE" ]] || {
    echo "source model profile not found: $SOURCE_PROFILE" >&2
    exit 2
  }
  SOURCE_MODE="$(stat -c '%a' "$SOURCE_PROFILE")"
  [[ "$SOURCE_MODE" == "600" || "$SOURCE_MODE" == "400" ]] || {
    echo "refusing source model profile with unsafe mode $SOURCE_MODE" >&2
    exit 2
  }
  MODEL_API_KEY="$(runuser -u "$WORKER_USER" -- python3 - "$SOURCE_PROFILE" <<'PY'
import json
import sys
from pathlib import Path

value = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
key = value.get("api_key")
if not isinstance(key, str) or not key:
    raise SystemExit("source model profile has no api_key")
sys.stdout.write(key)
PY
)"
else
  echo "[2/6] Read model API key without echo"
  read -r -s -p "Model API key: " MODEL_API_KEY
  printf '\n'
fi
[[ -n "$MODEL_API_KEY" ]] || { echo "empty API key" >&2; exit 2; }

echo "[3/6] Verify key and discover accessible models"
MODELS_JSON="$(MODEL_API_KEY="$MODEL_API_KEY" python3 - "$MODELS_ENDPOINT" <<'PY'
import json
import os
import sys
import urllib.error
import urllib.request

url = sys.argv[1]
req = urllib.request.Request(
    url,
    headers={
        "Authorization": "Bearer " + os.environ["MODEL_API_KEY"],
        "User-Agent": "execution-fabric-model-http-rollout/0.2",
    },
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read(4 * 1024 * 1024)
except urllib.error.HTTPError as exc:
    body = exc.read(2048).decode("utf-8", errors="replace")
    raise SystemExit(f"model API probe failed: HTTP {exc.code}: {body}")
value = json.loads(raw.decode("utf-8"))
if isinstance(value, dict):
    rows = value.get("data") or value.get("models") or []
elif isinstance(value, list):
    rows = value
else:
    rows = []
ids = []
for row in rows:
    if isinstance(row, dict):
        mid = row.get("id") or row.get("model")
        if isinstance(mid, str) and mid:
            ids.append(mid)
ids = list(dict.fromkeys(ids))
if not ids:
    raise SystemExit("model API returned no accessible model IDs")
print(json.dumps(ids))
PY
)"

mapfile -t AVAILABLE_MODELS < <(
  python3 - "$MODELS_JSON" <<'PY'
import json, sys
for item in json.loads(sys.argv[1]):
    print(item)
PY
)

if [[ -n "$MODEL" ]]; then
  FOUND=0
  for item in "${AVAILABLE_MODELS[@]}"; do
    [[ "$item" == "$MODEL" ]] && FOUND=1
  done
  [[ "$FOUND" -eq 1 ]] || {
    echo "requested model is not accessible through this key: $MODEL" >&2
    printf '  %s\n' "${AVAILABLE_MODELS[@]}" >&2
    exit 2
  }
else
  echo "Accessible models:"
  select item in "${AVAILABLE_MODELS[@]}"; do
    if [[ -n "$item" ]]; then
      MODEL="$item"
      break
    fi
    echo "invalid selection" >&2
  done
fi

echo "selected_profile=$PROFILE"
echo "selected_model=$MODEL"
echo "selected_api_style=$API_STYLE"
echo "selected_provider=${PROVIDER:-<none>}"
echo "key_source=${REUSE_KEY_FROM_PROFILE:-terminal}"
printf "additional_model_profiles=%s\n" "${ADDITIONAL_MODEL_PROFILES[*]:-none}"

echo "[4/6] Install server-owned model profile"
install -d -m 700 -o "$WORKER_USER" -g "$WORKER_USER" "$PROFILE_DIR"
TMP_PROFILE="$(mktemp)"
trap 'rm -f "$TMP_PROFILE"; unset MODEL_API_KEY' EXIT
MODEL_API_KEY="$MODEL_API_KEY" MODEL="$MODEL" ENDPOINT="$ENDPOINT" API_STYLE="$API_STYLE" PROVIDER="$PROVIDER" python3 - "$TMP_PROFILE" <<'PY'
import json
import os
import sys
from pathlib import Path

value = {
    "endpoint": os.environ["ENDPOINT"],
    "api_key": os.environ["MODEL_API_KEY"],
    "allowed_models": [os.environ["MODEL"]],
    "default_model": os.environ["MODEL"],
    "api_style": os.environ["API_STYLE"],
}
provider = os.environ.get("PROVIDER", "")
if provider:
    value["provider_pin"] = {
        "only": [provider],
        "order": [provider],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
Path(sys.argv[1]).write_text(
    json.dumps(value, indent=2) + "\n",
    encoding="utf-8",
)
PY
install -m 600 -o "$WORKER_USER" -g "$WORKER_USER" \
  "$TMP_PROFILE" "$PROFILE_DIR/$PROFILE.json"
unset MODEL_API_KEY

echo "[5/6] Reinstall worker service with model profile authority"
INSTALL_ARGS=(
  bash "$BOOTSTRAP/deploy/install_worker_agent.sh"
  --user "$WORKER_USER"
  --bootstrap-dir "$BOOTSTRAP"
  --broker "$BROKER"
  --ca-file "$CA_FILE"
  --worker-token-file "$TOKEN_FILE"
  --dest-root "$DEST_ROOT"
  --allow-interactive-exec
  --allow-interactive-network
  --allow-python-deps
  --model-profile-dir "$PROFILE_DIR"
  --allow-model-profile "$PROFILE"
)
for profile in "${ADDITIONAL_MODEL_PROFILES[@]}"; do
  INSTALL_ARGS+=(--allow-model-profile "$profile")
done
"${INSTALL_ARGS[@]}"

echo "[6/6] Verify service and profile non-leakage"
systemctl is-active --quiet execution-fabric-worker-git.service
UNIT="$(systemctl cat execution-fabric-worker-git.service)"
grep -F -- "--model-profile-dir $PROFILE_DIR" <<<"$UNIT" >/dev/null
grep -F -- "--allow-model-profile $PROFILE" <<<"$UNIT" >/dev/null
for profile in "${ADDITIONAL_MODEL_PROFILES[@]}"; do
  grep -F -- "--allow-model-profile $profile" <<<"$UNIT" >/dev/null
done
if grep -Eq 'sk-[A-Za-z0-9]+' <<<"$UNIT"; then
  echo "refusing deployment: API key leaked into systemd unit" >&2
  exit 3
fi

runuser -u "$WORKER_USER" -- python3 - "$PROFILE_DIR/$PROFILE.json" "$MODEL" "$ENDPOINT" "$PROFILE" "$API_STYLE" "$PROVIDER" <<'PY'
import json
import stat
import sys
from pathlib import Path

path = Path(sys.argv[1])
expected_model = sys.argv[2]
expected_endpoint = sys.argv[3]
expected_profile = sys.argv[4]
expected_api_style = sys.argv[5]
expected_provider = sys.argv[6]
value = json.loads(path.read_text(encoding="utf-8"))
mode = stat.S_IMODE(path.stat().st_mode)
assert mode == 0o600, oct(mode)
assert value["endpoint"] == expected_endpoint
assert value["default_model"] == expected_model
assert value["allowed_models"] == [expected_model]
assert value["api_style"] == expected_api_style
if expected_provider:
    assert value["provider_pin"] == {
        "only": [expected_provider],
        "order": [expected_provider],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
else:
    assert "provider_pin" not in value
assert isinstance(value["api_key"], str) and value["api_key"]
print("MODEL PROFILE LOCAL CHECK: PASS")
print("profile=" + expected_profile)
print("model=" + expected_model)
print("api_style=" + expected_api_style)
print("provider=" + (expected_provider or "<none>"))
PY

echo "MODEL_HTTP WORKER ROLLOUT: PASS"
echo "worker_sha=$WORKER_SHA"
echo "profile=$PROFILE"
echo "model=$MODEL"
printf "allowed_model_profiles=%s\n" "$PROFILE ${ADDITIONAL_MODEL_PROFILES[*]:-}"
