from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import worker_agent


def _profile(root: Path, *, provider: str = "anthropic") -> tuple[argparse.Namespace, str]:
    profiles = root / "profiles"
    profiles.mkdir()
    secret = "sk-test-secret-must-not-leak"
    path = profiles / "openrouter-sonnet45-anthropic.json"
    path.write_text(
        json.dumps(
            {
                "endpoint": "https://openrouter.ai/api/v1/messages",
                "api_key": secret,
                "allowed_models": ["anthropic/claude-sonnet-4.5"],
                "default_model": "anthropic/claude-sonnet-4.5",
                "api_style": "anthropic_messages",
                "provider_pin": {
                    "only": [provider],
                    "order": [provider],
                    "allow_fallbacks": False,
                    "require_parameters": True,
                },
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return argparse.Namespace(
        model_profile_dir=profiles,
        allow_model_profile=["openrouter-sonnet45-anthropic"],
    ), secret


def test_provider_pin_is_profile_owned_and_strict(tmp_path: Path):
    args, _ = _profile(tmp_path)
    loaded = worker_agent._load_model_profile(args, "openrouter-sonnet45-anthropic")
    assert loaded["api_style"] == "anthropic_messages"
    assert loaded["provider_pin"] == {
        "only": ["anthropic"],
        "order": ["anthropic"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }

    profile = tmp_path / "profiles" / "openrouter-sonnet45-anthropic.json"
    value = json.loads(profile.read_text(encoding="utf-8"))
    value["provider_pin"]["allow_fallbacks"] = True
    profile.write_text(json.dumps(value), encoding="utf-8")
    profile.chmod(0o600)
    with pytest.raises(worker_agent.WorkerAgentError, match="allow_fallbacks=false"):
        worker_agent._load_model_profile(args, "openrouter-sonnet45-anthropic")


def test_anthropic_messages_requires_max_tokens(tmp_path: Path):
    args, _ = _profile(tmp_path)
    profile = worker_agent._load_model_profile(args, "openrouter-sonnet45-anthropic")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "case.json").write_text(
        json.dumps({
            "schema_version": 1,
            "messages": [{"role": "user", "content": "hello"}],
        }),
        encoding="utf-8",
    )
    with pytest.raises(worker_agent.WorkerAgentError, match="require max_tokens"):
        worker_agent._load_model_request(workspace, {"entrypoint": "case.json"}, profile)


def test_model_http_injects_provider_pin_and_preserves_raw_evidence(tmp_path: Path):
    args, secret = _profile(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "case.json").write_text(
        json.dumps({
            "schema_version": 1,
            "model": "anthropic/claude-sonnet-4.5",
            "messages": [{"role": "user", "content": "hello"}],
            "parameters": {"max_tokens": 128},
        }),
        encoding="utf-8",
    )
    spec = {
        "execution_id": "iex-model-provider-pin",
        "entrypoint": "case.json",
        "model_profile": "openrouter-sonnet45-anthropic",
        "timeout_seconds": 30,
        "max_output_chars": 10000,
        "max_artifacts": 10,
        "max_artifact_bytes": 65536,
        "max_total_artifact_bytes": 262144,
        "artifacts": [
            "output/model-http-result.json",
            "output/model-http-request.body",
            "output/model-http-response.body",
            "output/model-http-response.headers.json",
        ],
        "network_mode": "system_default",
    }
    captured = {}

    class FakeResponse:
        status = 200
        headers = {"x-request-id": "req-test", "set-cookie": "secret-cookie"}
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, _limit):
            return json.dumps({
                "id": "msg-test",
                "model": "anthropic/claude-sonnet-4.5",
                "provider": "anthropic",
                "content": [{"type": "text", "text": "hello from sonnet"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 4},
            }).encode("utf-8")

    def fake_urlopen(req, timeout):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["authorization"] = req.get_header("Authorization")
        return FakeResponse()

    with patch("worker_agent.urllib.request.urlopen", side_effect=fake_urlopen):
        receipt = worker_agent._execute_model_http(
            args=args,
            spec=spec,
            workspace=workspace,
            repository="tcjj3/model-continuity-lab",
            commit="a" * 40,
        )

    assert captured["authorization"] == f"Bearer {secret}"
    assert captured["body"]["provider"] == {
        "only": ["anthropic"],
        "order": ["anthropic"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
    assert captured["body"]["max_tokens"] == 128
    assert "stream" not in captured["body"]
    assert receipt["status"] == "succeeded"
    assert receipt["environment"]["api_style"] == "anthropic_messages"
    assert receipt["environment"]["provider_pin"]["only"] == ["anthropic"]

    request_body = json.loads(
        (workspace / "output" / "model-http-request.body").read_text(encoding="utf-8")
    )
    assert request_body == captured["body"]
    response_body = json.loads(
        (workspace / "output" / "model-http-response.body").read_text(encoding="utf-8")
    )
    assert response_body["provider"] == "anthropic"
    headers = json.loads(
        (workspace / "output" / "model-http-response.headers.json").read_text(encoding="utf-8")
    )
    assert headers["x-request-id"] == "req-test"
    assert "set-cookie" not in {k.lower() for k in headers}
    assert secret not in json.dumps(receipt)
    for artifact in receipt["artifacts"]:
        assert secret not in base64.b64decode(artifact["content_base64"]).decode(
            "utf-8", errors="ignore"
        )
