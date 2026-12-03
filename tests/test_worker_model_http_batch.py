from __future__ import annotations

import argparse
import base64
import io
import json
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch

import worker_agent


def _profile(root: Path) -> argparse.Namespace:
    profiles = root / "profiles"
    profiles.mkdir()
    profile = profiles / "openrouter-gpt56-sol.json"
    profile.write_text(
        json.dumps(
            {
                "endpoint": "https://openrouter.example/v1/chat/completions",
                "api_key": "sk-test-secret-must-not-leak",
                "allowed_models": ["openai/gpt-5.6-sol"],
                "default_model": "openai/gpt-5.6-sol",
                "api_style": "openai_chat",
                "provider_pin": {
                    "only": ["openai"],
                    "order": ["openai"],
                    "allow_fallbacks": False,
                    "require_parameters": True,
                },
            }
        ),
        encoding="utf-8",
    )
    profile.chmod(0o600)
    return argparse.Namespace(
        model_profile_dir=profiles,
        allow_model_profile=["openrouter-gpt56-sol"],
    )


def _spec() -> dict:
    return {
        "execution_id": "iex-batch-test",
        "entrypoint": "batch.json",
        "model_profile": "openrouter-gpt56-sol",
        "timeout_seconds": 60,
        "max_output_chars": 10000,
        "max_artifacts": 20,
        "max_artifact_bytes": 1048576,
        "max_total_artifact_bytes": 4194304,
        "artifacts": ["output/model-http-result.json"],
        "network_mode": "system_default",
    }


def _response(text: str, cost: float):
    payload = {
        "model": "openai/gpt-5.6-sol",
        "provider": "OpenAI",
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"cost": cost},
    }

    class Response:
        status = 200
        headers = {"x-test": "ok"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _limit):
            return json.dumps(payload).encode("utf-8")

    return Response()


def test_batch_request_loads_multiple_cases_and_merges_defaults():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        args = _profile(root)
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "batch.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "model": "openai/gpt-5.6-sol",
                    "parameters": {"temperature": 0, "max_tokens": 64},
                    "cases": [
                        {
                            "case_id": "a",
                            "messages": [{"role": "user", "content": "A"}],
                        },
                        {
                            "case_id": "b",
                            "messages": [{"role": "user", "content": "B"}],
                            "parameters": {"max_tokens": 96},
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        profile = worker_agent._load_model_profile(args, "openrouter-gpt56-sol")
        value = worker_agent._load_model_request(workspace, _spec(), profile)
        assert value["schema_version"] == 2
        assert [item["case_id"] for item in value["cases"]] == ["a", "b"]
        assert value["cases"][0]["parameters"]["max_tokens"] == 64
        assert value["cases"][1]["parameters"]["temperature"] == 0
        assert value["cases"][1]["parameters"]["max_tokens"] == 96


def test_batch_continues_after_http_error_and_accumulates_cost():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        args = _profile(root)
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "batch.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "model": "openai/gpt-5.6-sol",
                    "continue_on_error": True,
                    "parameters": {"temperature": 0, "max_tokens": 64},
                    "cases": [
                        {
                            "case_id": "first",
                            "messages": [{"role": "user", "content": "one"}],
                        },
                        {
                            "case_id": "middle-fails",
                            "messages": [{"role": "user", "content": "two"}],
                        },
                        {
                            "case_id": "last",
                            "messages": [{"role": "user", "content": "three"}],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        error_body = json.dumps({"error": {"message": "synthetic"}}).encode("utf-8")
        http_error = urllib.error.HTTPError(
            "https://openrouter.example/v1/chat/completions",
            429,
            "rate limited",
            {},
            io.BytesIO(error_body),
        )
        calls = [_response("one-ok", 0.001), http_error, _response("three-ok", 0.002)]

        def fake_urlopen(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            assert body["provider"] == {
                "only": ["openai"],
                "order": ["openai"],
                "allow_fallbacks": False,
                "require_parameters": True,
            }
            item = calls.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch("worker_agent.urllib.request.urlopen", side_effect=fake_urlopen):
            receipt = worker_agent._execute_model_http(
                args=args,
                spec=_spec(),
                workspace=workspace,
                repository="tcjj3/model-behavior-lab",
                commit="a" * 40,
            )

        assert receipt["status"] == "failed"
        assert receipt["returncode"] == 1
        assert receipt["environment"]["case_count"] == 3
        assert not calls
        result = json.loads(
            (workspace / "output/model-http-result.json").read_text(encoding="utf-8")
        )
        assert result["batch"] is True
        assert result["success_count"] == 2
        assert result["error_count"] == 1
        assert abs(result["reported_total_cost"] - 0.003) < 1e-12
        assert [item["status"] for item in result["cases"]] == ["ok", "error", "ok"]
        assert result["cases"][2]["assistant_text"] == "three-ok"

        serialized_receipt = json.dumps(receipt)
        serialized_result = json.dumps(result)
        assert "sk-test-secret-must-not-leak" not in serialized_receipt
        assert "sk-test-secret-must-not-leak" not in serialized_result

        artifact = base64.b64decode(receipt["artifacts"][0]["content_base64"])
        assert b"three-ok" in artifact
        assert b"sk-test-secret-must-not-leak" not in artifact


def test_batch_case_ids_must_be_unique():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        args = _profile(root)
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "batch.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "model": "openai/gpt-5.6-sol",
                    "parameters": {"max_tokens": 64},
                    "cases": [
                        {
                            "case_id": "dup",
                            "messages": [{"role": "user", "content": "one"}],
                        },
                        {
                            "case_id": "dup",
                            "messages": [{"role": "user", "content": "two"}],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        profile = worker_agent._load_model_profile(args, "openrouter-gpt56-sol")
        try:
            worker_agent._load_model_request(workspace, _spec(), profile)
        except worker_agent.WorkerAgentError as exc:
            assert "unique and canonical" in str(exc)
        else:
            raise AssertionError("duplicate case IDs were accepted")
