import io
import json
import os
import ssl
import stat
import subprocess
import tempfile
import urllib.error
import unittest
from pathlib import Path
from unittest.mock import patch

import worker_git


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class WorkerGitTests(unittest.TestCase):
    def test_broker_requires_https(self):
        with self.assertRaises(worker_git.WorkerGitError):
            worker_git._broker_url("http://core:9443", "/v1/github/credentials")

    def test_worker_token_permissions_fail_closed(self):
        if os.name != "posix":
            self.skipTest("POSIX permission test")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("secret\n", encoding="utf-8")
            path.chmod(0o644)
            with self.assertRaises(worker_git.WorkerGitError):
                worker_git._read_secret_file(path)

    def test_request_credential_never_places_worker_token_in_url(self):
        seen = {}

        def opener(request, timeout, context):
            seen["url"] = request.full_url
            seen["authorization"] = request.headers["Authorization"]
            seen["body"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse(
                {
                    "credential_id": "ghc_test",
                    "repository": "tcjj3/ExecutionFabric",
                    "username": "x-access-token",
                    "password": "github-token",
                    "permissions": {"contents": "read"},
                    "expires_at": "2030-01-01T00:00:00Z",
                }
            )

        with patch("worker_git.urllib.request.urlopen", side_effect=opener):
            result = worker_git.request_credential(
                broker="https://core.example:9443",
                context=ssl.create_default_context(),
                worker_token="worker-secret",
                run_id="run",
                lease_id="lease",
                fencing_token=4,
                repository="tcjj3/ExecutionFabric",
            )
        self.assertEqual(result["password"], "github-token")
        self.assertNotIn("worker-secret", seen["url"])
        self.assertEqual(seen["authorization"], "Bearer worker-secret")
        self.assertEqual(seen["body"]["repository"], "tcjj3/ExecutionFabric")

    def test_broker_safe_detail_is_reported_without_payload(self):
        body = json.dumps(
            {
                "error": "invalid_request",
                "detail": "invalid_value",
                "secret": "must-not-appear",
            }
        ).encode("utf-8")

        def opener(_request, timeout, context):
            raise urllib.error.HTTPError(
                "https://core.example:9443/v1/github/credentials",
                400,
                "Bad Request",
                hdrs=None,
                fp=io.BytesIO(body),
            )

        with patch("worker_git.urllib.request.urlopen", side_effect=opener):
            with self.assertRaisesRegex(
                worker_git.WorkerGitError,
                r"\[github_credentials\].*invalid_request/invalid_value$",
            ) as exc:
                worker_git.request_credential(
                    broker="https://core.example:9443",
                    context=ssl.create_default_context(),
                    worker_token="worker-secret",
                    run_id="run",
                    lease_id="lease",
                    fencing_token=4,
                    repository="tcjj3/OpenExplorationRuntime",
                )
        self.assertNotIn("must-not-appear", str(exc.exception))

    def test_broker_operation_labels_are_non_secret(self):
        self.assertEqual(
            worker_git._broker_operation(
                "https://core.example:9443/v1/github/credentials"
            ),
            "github_credentials",
        )
        self.assertEqual(
            worker_git._broker_operation(
                "https://core.example:9443/v1/worker/complete"
            ),
            "worker_complete",
        )
        self.assertEqual(
            worker_git._broker_operation(
                "https://core.example:9443/v1/unknown?token=secret"
            ),
            "broker_request",
        )

    def test_git_token_stays_out_of_argv(self):
        seen = {}

        def fake_run(command, **kwargs):
            seen["command"] = command
            seen["env"] = kwargs["env"]
            askpass = Path(kwargs["env"]["GIT_ASKPASS"])
            self.assertTrue(askpass.exists())
            self.assertEqual(stat.S_IMODE(askpass.stat().st_mode), 0o700)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with patch("worker_git.shutil.which", return_value="/usr/bin/git"):
            with patch("worker_git.subprocess.run", side_effect=fake_run):
                worker_git._run_git(
                    ["ls-remote", "https://github.com/tcjj3/ExecutionFabric.git"],
                    username="x-access-token",
                    password="github-secret",
                )
        self.assertNotIn("github-secret", " ".join(seen["command"]))
        self.assertEqual(seen["env"]["EF_GIT_PASSWORD"], "github-secret")

    def test_remote_is_clean_https(self):
        self.assertEqual(
            worker_git._remote("tcjj3/ExecutionFabric"),
            "https://github.com/tcjj3/ExecutionFabric.git",
        )


if __name__ == "__main__":
    unittest.main()
