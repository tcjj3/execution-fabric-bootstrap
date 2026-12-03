from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy/install_worker_agent.sh"
MODEL_HTTP = ROOT / "deploy/rollout_model_http_worker.sh"
TRUSTED_WORKER = ROOT / "deploy/rollout_trusted_owner_worker.sh"
TRUSTED_CORE = ROOT / "deploy/rollout_trusted_owner_core_from_bootstrap.sh"
MODEL_CORE = ROOT / "deploy/rollout_model_http_core_from_bootstrap.sh"


def _bash_syntax(path: Path) -> None:
    proc = subprocess.run(
        ["bash", "-n", str(path)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_trusted_owner_related_shell_syntax():
    for path in (INSTALL, MODEL_HTTP, TRUSTED_WORKER, TRUSTED_CORE, MODEL_CORE):
        _bash_syntax(path)


def test_worker_installer_supports_all_local_profiles():
    text = INSTALL.read_text(encoding="utf-8")
    assert "--allow-all-model-profiles" in text
    assert "allow_all_model_profiles=" in text


def test_model_http_worker_rollout_does_not_narrow_profile_authority():
    text = MODEL_HTTP.read_text(encoding="utf-8")
    assert "--allow-all-model-profiles" in text
    assert "--allow-model-profile" not in text
    assert "model_profile_authority=all-valid-local-profiles" in text


def test_old_core_wrapper_delegates_to_trusted_owner_rollout():
    text = MODEL_CORE.read_text(encoding="utf-8")
    assert "rollout_trusted_owner_core_from_bootstrap.sh" in text


def test_trusted_owner_worker_rollout_does_not_require_model_secret():
    text = TRUSTED_WORKER.read_text(encoding="utf-8")
    assert "--allow-all-model-profiles" in text
    assert "api_key_reentry=not_required" in text
    assert "read -r -s" not in text
    assert "MODEL_API_KEY" not in text
