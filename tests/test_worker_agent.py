import argparse
import base64
import hashlib
import json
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

    def test_renew_posts_live_lease_binding(self):
        lease = {
            "run_id": "run1",
            "lease_id": "lease1",
            "fencing_token": 7,
        }
        with patch(
            "worker_agent.worker_git._post_json",
            return_value={"renewed": True},
        ) as posted:
            self.assertTrue(
                worker_agent.renew(
                    broker="https://core:9443",
                    context=object(),
                    worker_token="token",
                    lease=lease,
                    seconds=900,
                )
            )
        self.assertEqual(posted.call_args.kwargs["value"]["run_id"], "run1")
        self.assertEqual(posted.call_args.kwargs["value"]["lease_id"], "lease1")
        self.assertEqual(posted.call_args.kwargs["value"]["fencing_token"], 7)
        self.assertEqual(posted.call_args.kwargs["value"]["seconds"], 900)


    def test_validate_interactive_spec_binds_exact_commit_and_hash(self):
        spec = {
            "protocol_version": "0.1",
            "execution_id": "iex-1",
            "source_repository": "tcjj3/demo",
            "source_commit": "a" * 40,
            "runner_profile": "python",
            "entrypoint": "main.py",
            "args": [],
            "cwd": ".",
            "network_mode": "none",
            "timeout_seconds": 60,
            "selector": {},
            "requirements_path": None,
            "artifacts": ["output/*.json"],
            "environment": {"MODE": "test"},
            "max_output_chars": 1000,
            "max_artifacts": 5,
            "max_artifact_bytes": 1024,
            "max_total_artifact_bytes": 4096,
            "metadata": {},
        }
        raw = json.dumps(
            spec,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        lease = {
            "request": {
                "payload": {
                    "handler": "interactive_execute",
                    "spec": spec,
                    "spec_sha256": hashlib.sha256(raw).hexdigest(),
                }
            }
        }
        parsed = worker_agent._validate_interactive_spec(
            lease,
            "tcjj3/demo",
            "a" * 40,
        )
        self.assertEqual(parsed["execution_id"], "iex-1")
        self.assertEqual(parsed["entrypoint"], "main.py")

    def test_validate_interactive_spec_rejects_reserved_env(self):
        spec = {
            "protocol_version": "0.1",
            "execution_id": "iex-1",
            "source_repository": "tcjj3/demo",
            "source_commit": "a" * 40,
            "runner_profile": "python",
            "entrypoint": "main.py",
            "network_mode": "none",
            "environment": {"GITHUB_TOKEN": "nope"},
        }
        raw = json.dumps(
            spec,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        lease = {
            "request": {
                "payload": {
                    "handler": "interactive_execute",
                    "spec": spec,
                    "spec_sha256": hashlib.sha256(raw).hexdigest(),
                }
            }
        }
        with self.assertRaisesRegex(
            worker_agent.WorkerAgentError,
            "reserved interactive environment",
        ):
            worker_agent._validate_interactive_spec(
                lease,
                "tcjj3/demo",
                "a" * 40,
            )

    def test_sandbox_network_is_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            isolated = worker_agent._sandbox_command(
                bwrap="/usr/bin/bwrap",
                workspace=workspace,
                cwd=".",
                argv=["/usr/bin/python3", "/workspace/main.py"],
                environment={},
                network_enabled=False,
            )
            online = worker_agent._sandbox_command(
                bwrap="/usr/bin/bwrap",
                workspace=workspace,
                cwd=".",
                argv=["/usr/bin/python3", "/workspace/main.py"],
                environment={},
                network_enabled=True,
            )
        self.assertNotIn("--share-net", isolated)
        self.assertIn("--share-net", online)
        self.assertIn("--clearenv", isolated)

    def test_collect_artifacts_inlines_bounded_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "out").mkdir()
            (root / "out" / "result.json").write_bytes(b'{"ok":true}')
            spec = {
                "artifacts": ["out/*.json"],
                "max_artifact_bytes": 1024,
                "max_total_artifact_bytes": 2048,
                "max_artifacts": 5,
            }
            records = worker_agent._collect_artifacts(root, spec)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["path"], "out/result.json")
        self.assertEqual(
            base64.b64decode(records[0]["content_base64"]),
            b'{"ok":true}',
        )

    def test_interactive_execution_failure_is_completed_as_evidence(self):
        lease = {
            "run_id": "run-iex",
            "lease_id": "lease-iex",
            "fencing_token": 4,
            "request": {
                "payload": {
                    "handler": "interactive_execute",
                    "spec": {},
                    "spec_sha256": "x",
                },
                "source": {
                    "kind": "git",
                    "repository": "tcjj3/demo",
                    "revision": "a" * 40,
                },
            },
        }
        credential = {
            "credential_id": "ghc1",
            "repository": "tcjj3/demo",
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
            allow_interactive_exec=True,
            allow_interactive_network=False,
            allow_python_deps=False,
            exec_spool_root=None,
        )
        interactive = {
            "protocol_version": "0.1",
            "execution_id": "iex-1",
            "status": "failed",
            "source_repository": "tcjj3/demo",
            "source_commit": "a" * 40,
            "runner_profile": "python",
            "network_mode": "none",
            "returncode": 1,
            "timed_out": False,
            "stdout": "",
            "stderr": "boom",
            "output_truncated": False,
            "artifacts": [],
            "environment": {"sandbox": "bubblewrap"},
            "evidence_sha256": "b" * 64,
            "error": None,
        }
        with patch("worker_agent.worker_git._ssl_context", return_value=object()), \
             patch("worker_agent.worker_git._read_secret_file", return_value="worker"), \
             patch("worker_agent.claim", return_value=lease), \
             patch("worker_agent.worker_git.request_credential", return_value=credential), \
             patch("worker_agent._git_materialize", return_value="a" * 40), \
             patch("worker_agent._execute_interactive", return_value=interactive), \
             patch("worker_agent.complete", return_value=True) as completed, \
             patch("worker_agent.worker_git.revoke_credential", return_value=True):
            self.assertTrue(worker_agent.run_once(args))
        receipt = completed.call_args.kwargs["receipt"]
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["operation"], "interactive_execute")
        self.assertEqual(
            receipt["interactive_execution"]["evidence_sha256"],
            "b" * 64,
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
