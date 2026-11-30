import argparse
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import worker_agent


class WorkerAgentTests(unittest.TestCase):
    def test_source_from_lease(self):
        repo, ref = worker_agent._source_from_lease(
            {
                "request": {
                    "source": {
                        "kind": "git",
                        "repository": "tcjj3/ExecutionFabric",
                        "revision": "main",
                    }
                }
            }
        )
        self.assertEqual(repo, "tcjj3/ExecutionFabric")
        self.assertEqual(ref, "main")

    def test_safe_destination(self):
        root = Path("/tmp/root")
        self.assertEqual(
            worker_agent._safe_destination(root, "tcjj3/ExecutionFabric"),
            root / "tcjj3" / "ExecutionFabric",
        )

    def test_claim_idle(self):
        with patch("worker_agent.worker_git._post_json", return_value={"lease": None}):
            self.assertIsNone(
                worker_agent.claim(
                    broker="https://core:9443",
                    context=object(),
                    worker_token="token",
                    lease_seconds=900,
                )
            )

    def test_run_once_claims_materializes_and_completes(self):
        lease = {
            "run_id": "run1",
            "lease_id": "lease1",
            "fencing_token": 3,
            "request": {
                "source": {
                    "kind": "git",
                    "repository": "tcjj3/ExecutionFabric",
                    "revision": "main",
                }
            },
        }
        credential = {
            "credential_id": "ghc1",
            "repository": "tcjj3/ExecutionFabric",
            "username": "x-access-token",
            "password": "secret",
            "expires_at": "2030-01-01T00:00:00Z",
        }
        args = argparse.Namespace(
            broker="https://core:9443",
            ca_file=None,
            worker_token_file=Path("/tmp/token"),
            dest_root=Path("/tmp/sources"),
            lease_seconds=900,
            requeue_on_failure=False,
        )
        with patch("worker_agent.worker_git._ssl_context", return_value=object()), \
             patch("worker_agent.worker_git._read_secret_file", return_value="worker"), \
             patch("worker_agent.claim", return_value=lease), \
             patch("worker_agent.worker_git.request_credential", return_value=credential), \
             patch("worker_agent._git_materialize", return_value="a" * 40), \
             patch("worker_agent.complete", return_value=True) as completed, \
             patch("worker_agent.worker_git.revoke_credential", return_value=True):
            self.assertTrue(worker_agent.run_once(args))
        completed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
