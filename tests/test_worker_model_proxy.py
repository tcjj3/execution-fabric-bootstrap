from __future__ import annotations

import argparse
import hashlib
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import worker_agent
from model_proxy import LeaseModelProxy, ModelProxyError


def _profile(tmp_path: Path, endpoint: str, *, models=None) -> argparse.Namespace:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    path = profiles / "coconstruct-live.json"
    path.write_text(
        json.dumps(
            {
                "endpoint": endpoint,
                "api_key": "upstream-long-lived-secret",
                "allowed_models": models or ["model-a", "model-b", "model-judge"],
                "default_model": "model-a",
                "api_style": "openai_chat",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return argparse.Namespace(
        model_profile_dir=profiles,
        allow_model_profile=["coconstruct-live"],
    )


def _spec(*, network_mode="system_default") -> dict:
    return {
        "protocol_version": "0.1",
        "execution_id": "iex-proxy-test",
        "source_repository": "tcjj3/demo",
        "source_commit": "a" * 40,
        "runner_profile": "python",
        "entrypoint": "main.py",
        "args": [],
        "cwd": ".",
        "network_mode": network_mode,
        "timeout_seconds": 60,
        "selector": {},
        "requirements_path": None,
        "model_profile": "coconstruct-live",
        "artifacts": [],
        "environment": {},
        "max_output_chars": 10000,
        "max_artifacts": 5,
        "max_artifact_bytes": 4096,
        "max_total_artifact_bytes": 16384,
        "metadata": {},
    }


def _lease(spec: dict) -> dict:
    canonical = json.dumps(
        spec,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "request": {
            "payload": {
                "spec": spec,
                "spec_sha256": hashlib.sha256(canonical).hexdigest(),
            }
        }
    }


def test_python_model_profile_requires_network_and_is_accepted_when_networked():
    spec = _spec()
    value = worker_agent._validate_interactive_spec(
        _lease(spec), "tcjj3/demo", "a" * 40
    )
    assert value["model_profile"] == "coconstruct-live"

    denied = _spec(network_mode="none")
    with pytest.raises(
        worker_agent.WorkerAgentError,
        match="requires network_mode=system_default",
    ):
        worker_agent._validate_interactive_spec(
            _lease(denied), "tcjj3/demo", "a" * 40
        )


def test_lease_proxy_forwards_with_server_owned_key_and_enforces_model(tmp_path):
    observed = {}

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            return

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            body = self.rfile.read(length)
            observed["authorization"] = self.headers.get("Authorization")
            observed["body"] = json.loads(body.decode("utf-8"))
            payload = json.dumps(
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": "proxy-ok"}}
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = (
            f"http://127.0.0.1:{upstream.server_address[1]}/v1/chat/completions"
        )
        args = _profile(tmp_path, endpoint)
        profile = worker_agent._load_model_profile(args, "coconstruct-live")

        with LeaseModelProxy(profile, timeout_seconds=10) as proxy:
            request = urllib.request.Request(
                proxy.base_url + "/chat/completions",
                data=json.dumps(
                    {
                        "model": "model-b",
                        "messages": [{"role": "user", "content": "hello"}],
                        "stream": False,
                    }
                ).encode("utf-8"),
                headers={
                    "Authorization": "Bearer " + proxy.api_key,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                value = json.loads(response.read().decode("utf-8"))
            assert value["choices"][0]["message"]["content"] == "proxy-ok"
            assert observed["authorization"] == "Bearer upstream-long-lived-secret"
            assert observed["body"]["model"] == "model-b"
            assert "upstream-long-lived-secret" not in json.dumps(value)

            denied = urllib.request.Request(
                proxy.base_url + "/chat/completions",
                data=json.dumps(
                    {
                        "model": "not-allowed",
                        "messages": [{"role": "user", "content": "hello"}],
                    }
                ).encode("utf-8"),
                headers={
                    "Authorization": "Bearer " + proxy.api_key,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(denied, timeout=5)
            assert exc.value.code == 403

            bad_token = urllib.request.Request(
                proxy.base_url + "/chat/completions",
                data=json.dumps(
                    {
                        "model": "model-a",
                        "messages": [{"role": "user", "content": "hello"}],
                    }
                ).encode("utf-8"),
                headers={
                    "Authorization": "Bearer wrong-token",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(bad_token, timeout=5)
            assert exc.value.code == 401

            assert proxy.api_key not in proxy.redact(
                "before " + proxy.api_key + " after"
            )
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=2)


def test_proxy_rejects_non_openai_profile():
    with pytest.raises(ModelProxyError, match="api_style=openai_chat"):
        LeaseModelProxy(
            {
                "api_style": "anthropic_messages",
                "endpoint": "https://example.invalid",
                "api_key": "secret",
                "allowed_models": ["m"],
            },
            timeout_seconds=10,
        )
