from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bootstrap


def decode_segment(segment: str) -> dict:
    segment += "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(segment.encode("ascii")))


class FakeResponse:
    def __init__(self, payload: bytes = b"{}"):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class BootstrapTests(unittest.TestCase):
    def test_jwt_claims_and_rs256_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "app.pem"
            key.write_text("dummy", encoding="utf-8")
            key.chmod(0o600)

            def run(command, *, input, capture_output, check):
                self.assertIn("dgst", command)
                self.assertEqual(input.count(b"."), 1)
                return subprocess.CompletedProcess(command, 0, stdout=b"signature", stderr=b"")

            token = bootstrap.build_app_jwt(
                "5964402", key, now=1_700_000_000, run=run
            )
            header, claims, signature = token.split(".")
            self.assertEqual(
                decode_segment(header), {"alg": "RS256", "typ": "JWT"}
            )
            self.assertEqual(
                decode_segment(claims),
                {
                    "iat": 1_699_999_940,
                    "exp": 1_700_000_540,
                    "iss": "5964402",
                },
            )
            self.assertTrue(signature)

    def test_key_permissions_fail_closed(self):
        if os.name != "posix":
            self.skipTest("POSIX permission check")
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "app.pem"
            key.write_text("dummy", encoding="utf-8")
            key.chmod(0o644)
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.build_app_jwt(
                    "issuer",
                    key,
                    now=1,
                    run=lambda *_a, **_kw: None,
                )

    def test_installation_token_is_single_repo_read_only(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["body"] = json.loads(request.data.decode("utf-8"))
            seen["authorization"] = request.headers["Authorization"]
            seen["version"] = request.headers["X-github-api-version"]
            seen["timeout"] = timeout
            return FakeResponse(
                json.dumps(
                    {
                        "token": "secret-token",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                ).encode("utf-8")
            )

        token, expires = bootstrap.issue_installation_token(
            app_jwt="jwt-value",
            installation_id=186768584,
            repository="tcjj3/ExecutionFabric",
            opener=opener,
        )
        self.assertEqual(token, "secret-token")
        self.assertEqual(expires, "2030-01-01T00:00:00Z")
        self.assertTrue(
            seen["url"].endswith(
                "/app/installations/186768584/access_tokens"
            )
        )
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(
            seen["body"],
            {
                "repositories": ["ExecutionFabric"],
                "permissions": {"contents": "read"},
            },
        )
        self.assertEqual(seen["authorization"], "Bearer jwt-value")
        self.assertEqual(seen["version"], bootstrap.API_VERSION)

    def test_revoke_uses_installation_token(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["authorization"] = request.headers["Authorization"]
            return FakeResponse(b"")

        bootstrap.revoke_installation_token(
            "installation-token", opener=opener
        )
        self.assertTrue(seen["url"].endswith("/installation/token"))
        self.assertEqual(seen["method"], "DELETE")
        self.assertEqual(
            seen["authorization"], "Bearer installation-token"
        )

    def test_clone_uses_askpass_and_clean_remote(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            if "clone" in command:
                env = kwargs["env"]
                self.assertEqual(
                    env["EF_BOOTSTRAP_GITHUB_TOKEN"], "secret-token"
                )
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                askpass = Path(env["GIT_ASKPASS"])
                self.assertTrue(askpass.exists())
                self.assertEqual(stat.S_IMODE(askpass.stat().st_mode), 0o700)
                destination = Path(command[-1])
                destination.mkdir()
                return subprocess.CompletedProcess(
                    command, 0, stdout="", stderr=""
                )
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="https://github.com/tcjj3/ExecutionFabric.git\n",
                stderr="",
            )

        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "ExecutionFabric"
            with patch.object(bootstrap, "_require_tool", side_effect=lambda n: n):
                bootstrap.clone_repository(
                    repository="tcjj3/ExecutionFabric",
                    destination=destination,
                    token="secret-token",
                    run=run,
                )

        clone_command = calls[0][0]
        self.assertNotIn("secret-token", " ".join(clone_command))
        self.assertIn(
            "https://github.com/tcjj3/ExecutionFabric.git", clone_command
        )

    def test_existing_destination_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "ExecutionFabric"
            destination.mkdir()
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.clone_repository(
                    repository="tcjj3/ExecutionFabric",
                    destination=destination,
                    token="secret",
                )


if __name__ == "__main__":
    unittest.main()
