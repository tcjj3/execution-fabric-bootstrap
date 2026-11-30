import json
import os
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import worker_git_push


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class WorkerGitPushTests(unittest.TestCase):
    def _repo(self, root: Path):
        repo = root / "repo"
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "a"], check=True, capture_output=True)
        subprocess.run(
            [
                "git", "-C", str(repo), "remote", "add", "origin",
                "https://github.com/tcjj3/ExecutionFabric.git",
            ],
            check=True,
        )
        sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        return repo, sha

    def test_cli_exposes_no_force_delete_target_or_commit_override(self):
        base = [
            "--broker", "https://core:9443",
            "--worker-token-file", "/tmp/token",
            "--grant-id", "gwg_test",
            "--repo-path", "/tmp/repo",
        ]
        for forbidden in (
            ["--force"],
            ["--force-with-lease"],
            ["--delete"],
            ["--target", "refs/heads/evil"],
            ["--commit", "b" * 40],
        ):
            with self.assertRaises(SystemExit):
                worker_git_push.parse_args(base + forbidden)

    def test_claim_requires_one_shot_non_force_non_delete(self):
        good = {
            "write": {
                "grant_id": "gwg",
                "repository": "tcjj3/ExecutionFabric",
                "source_commit": "a" * 40,
                "target_ref": "refs/heads/fix/a",
                "run_id": "run",
                "lease_id": "lease",
                "fencing_token": 1,
                "grant_expires_at": 2000,
                "one_shot": True,
                "force": False,
                "delete": False,
            }
        }
        with patch("worker_git_push.worker_git._post_json", return_value=good):
            binding = worker_git_push.claim_write(
                broker="https://core:9443",
                context=object(),
                worker_token="worker",
                grant_id="gwg",
            )
        self.assertEqual(binding["source_commit"], "a" * 40)

        bad = json.loads(json.dumps(good))
        bad["write"]["force"] = True
        with patch("worker_git_push.worker_git._post_json", return_value=bad):
            with self.assertRaises(worker_git_push.WorkerGitPushError):
                worker_git_push.claim_write(
                    broker="https://core:9443",
                    context=object(),
                    worker_token="worker",
                    grant_id="gwg",
                )

    def test_local_repo_must_have_clean_expected_origin_and_exact_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, sha = self._repo(Path(tmp))
            worker_git_push._verify_local_repo(
                repo, "tcjj3/ExecutionFabric", sha
            )
            with self.assertRaises(worker_git_push.WorkerGitPushError):
                worker_git_push._verify_local_repo(
                    repo, "tcjj3/ExecutionFabric", "b" * 40
                )

    def test_bundle_ref_rejects_noncanonical_grant_id(self):
        with self.assertRaises(worker_git_push.WorkerGitPushError):
            worker_git_push._bundle_ref("gwg_bad/ref")
        self.assertEqual(
            worker_git_push._bundle_ref("gwg_AbC-123_x"),
            "refs/ef-write/gwg_AbC-123_x",
        )

    def test_bundle_contains_only_approved_source_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha = self._repo(root)
            bundle = root / "approved.bundle"
            worker_git_push.create_exact_bundle(
                repo=repo,
                grant_id="gwg_test",
                source_commit=sha,
                destination=bundle,
            )
            out = subprocess.check_output(
                ["git", "bundle", "list-heads", str(bundle)],
                text=True,
            ).strip().splitlines()
            self.assertEqual(
                out,
                [sha + " refs/ef-write/gwg_test"],
            )

    def test_upload_sends_frozen_metadata_but_never_worker_token_in_url(self):
        binding = {
            "grant_id": "gwg",
            "repository": "tcjj3/ExecutionFabric",
            "source_commit": "a" * 40,
            "target_ref": "refs/heads/fix/a",
            "run_id": "run",
            "lease_id": "lease",
            "fencing_token": 7,
        }
        seen = {}

        def opener(request, timeout, context):
            seen["url"] = request.full_url
            seen["auth"] = request.headers["Authorization"]
            seen["headers"] = dict(request.header_items())
            seen["body"] = request.data
            return FakeResponse({
                "pushed": True,
                "grant_id": "gwg",
                "repository": "tcjj3/ExecutionFabric",
                "source_commit": "a" * 40,
                "target_ref": "refs/heads/fix/a",
                "credential_revoke_ok": True,
            })

        with patch("worker_git_push.urllib.request.urlopen", side_effect=opener):
            result = worker_git_push.upload_exact_bundle(
                broker="https://core.example:9443",
                context=ssl.create_default_context(),
                worker_token="WORKER_SECRET",
                binding=binding,
                bundle=b"BUNDLE_BYTES",
            )
        self.assertTrue(result["pushed"])
        self.assertNotIn("WORKER_SECRET", seen["url"])
        self.assertEqual(seen["auth"], "Bearer WORKER_SECRET")
        self.assertEqual(seen["body"], b"BUNDLE_BYTES")
        self.assertNotIn("password", result)
        self.assertNotIn("token", result)


if __name__ == "__main__":
    unittest.main()
