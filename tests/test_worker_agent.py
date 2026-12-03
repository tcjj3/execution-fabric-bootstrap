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

    def test_validate_repository_script_spec(self):
        spec = {
            "protocol_version": "0.1",
            "execution_id": "iex-script-1",
            "source_repository": "tcjj3/ai-infra-foundation",
            "source_commit": "a" * 40,
            "runner_profile": "repository_script",
            "entrypoint": "aif",
            "args": ["preflight"],
            "cwd": ".",
            "network_mode": "none",
            "timeout_seconds": 60,
            "selector": {},
            "requirements_path": None,
            "artifacts": [],
            "environment": {},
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
            "tcjj3/ai-infra-foundation",
            "a" * 40,
        )
        self.assertEqual(parsed["runner_profile"], "repository_script")
        self.assertEqual(parsed["entrypoint"], "aif")
        self.assertEqual(parsed["args"], ["preflight"])

        spec["requirements_path"] = "requirements.txt"
        raw = json.dumps(
            spec,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        lease["request"]["payload"]["spec_sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(
            worker_agent.WorkerAgentError,
            "does not accept requirements_path",
        ):
            worker_agent._validate_interactive_spec(
                lease,
                "tcjj3/ai-infra-foundation",
                "a" * 40,
            )

    def test_repository_script_executes_exact_entrypoint_without_shell_string(self):
        spec = {
            "protocol_version": "0.1",
            "execution_id": "iex-script-2",
            "source_repository": "tcjj3/ai-infra-foundation",
            "source_commit": "a" * 40,
            "runner_profile": "repository_script",
            "entrypoint": "aif",
            "args": ["preflight"],
            "cwd": ".",
            "network_mode": "none",
            "timeout_seconds": 60,
            "selector": {},
            "requirements_path": None,
            "artifacts": [],
            "environment": {},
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
        args = argparse.Namespace(
            allow_interactive_exec=True,
            allow_interactive_network=False,
            allow_python_deps=False,
            exec_spool_root=None,
        )

        captured = {}

        def export_snapshot(_repo, workspace):
            workspace.mkdir(parents=True, exist_ok=False)
            script = workspace / "aif"
            script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            script.chmod(0o755)

        def run_sandbox(**kwargs):
            captured["argv"] = kwargs["argv"]
            return 0, False, "ok", ""

        with tempfile.TemporaryDirectory() as temp, \
             patch("worker_agent.shutil.which", return_value="/usr/bin/bwrap"), \
             patch("worker_agent._export_tracked_snapshot", side_effect=export_snapshot), \
             patch("worker_agent._run_sandbox", side_effect=run_sandbox):
            receipt = worker_agent._execute_interactive(
                args=args,
                lease=lease,
                repository="tcjj3/ai-infra-foundation",
                revision="a" * 40,
                destination=Path(temp),
                commit="a" * 40,
            )

        self.assertEqual(captured["argv"], ["/workspace/aif", "preflight"])
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["runner_profile"], "repository_script")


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


    def test_model_profile_allow_all_accepts_valid_local_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profile = root / "openrouter-new-model.json"
            profile.write_text(
                json.dumps(
                    {
                        "endpoint": "https://openrouter.ai/api/v1/chat/completions",
                        "api_key": "sk-test-secret",
                        "allowed_models": ["demo-model"],
                        "default_model": "demo-model",
                    }
                ),
                encoding="utf-8",
            )
            profile.chmod(0o600)
            args = argparse.Namespace(
                model_profile_dir=root,
                allow_model_profile=[],
                allow_all_model_profiles=True,
            )
            loaded = worker_agent._load_model_profile(
                args, "openrouter-new-model"
            )
            self.assertEqual(loaded["default_model"], "demo-model")

            profile.chmod(0o644)
            with self.assertRaisesRegex(
                worker_agent.WorkerAgentError, "permissions"
            ):
                worker_agent._load_model_profile(
                    args, "openrouter-new-model"
                )


if __name__ == "__main__":
    unittest.main()


    def test_validate_model_http_spec_requires_profile_and_network(self):
        spec = {
            "protocol_version": "0.1",
            "execution_id": "iex-model-1",
            "source_repository": "tcjj3/demo",
            "source_commit": "a" * 40,
            "runner_profile": "model_http",
            "entrypoint": "cases/S01.json",
            "args": [],
            "cwd": ".",
            "network_mode": "system_default",
            "timeout_seconds": 60,
            "selector": {},
            "requirements_path": None,
            "model_profile": "openwebui-primary",
            "artifacts": ["output/model-http-result.json"],
            "environment": {},
            "max_output_chars": 1000,
            "max_artifacts": 5,
            "max_artifact_bytes": 65536,
            "max_total_artifact_bytes": 131072,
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
            lease, "tcjj3/demo", "a" * 40
        )
        self.assertEqual(parsed["model_profile"], "openwebui-primary")

        spec["network_mode"] = "none"
        raw = json.dumps(
            spec, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        lease["request"]["payload"]["spec_sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(worker_agent.WorkerAgentError, "system_default"):
            worker_agent._validate_interactive_spec(
                lease, "tcjj3/demo", "a" * 40
            )

    def test_model_profile_requires_private_worker_owned_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profile = root / "openwebui-primary.json"
            profile.write_text(
                json.dumps(
                    {
                        "endpoint": "http://127.0.0.1:3000/api/chat/completions",
                        "api_key": "sk-test-secret",
                        "allowed_models": ["demo-model"],
                        "default_model": "demo-model",
                    }
                ),
                encoding="utf-8",
            )
            profile.chmod(0o600)
            args = argparse.Namespace(
                model_profile_dir=root,
                allow_model_profile=["openwebui-primary"],
            )
            loaded = worker_agent._load_model_profile(
                args, "openwebui-primary"
            )
            self.assertEqual(loaded["default_model"], "demo-model")

            profile.chmod(0o644)
            with self.assertRaisesRegex(
                worker_agent.WorkerAgentError, "permissions"
            ):
                worker_agent._load_model_profile(
                    args, "openwebui-primary"
                )

    def test_model_http_receipt_never_contains_api_key(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _limit):
                return json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "hello from model",
                                }
                            }
                        ]
                    }
                ).encode("utf-8")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profiles = root / "profiles"
            profiles.mkdir()
            secret = "sk-test-secret-must-not-leak"
            profile = profiles / "openwebui-primary.json"
            profile.write_text(
                json.dumps(
                    {
                        "endpoint": "http://127.0.0.1:3000/api/chat/completions",
                        "api_key": secret,
                        "allowed_models": ["demo-model"],
                        "default_model": "demo-model",
                    }
                ),
                encoding="utf-8",
            )
            profile.chmod(0o600)

            workspace = root / "workspace"
            workspace.mkdir()
            request_file = workspace / "case.json"
            request_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "messages": [
                            {"role": "user", "content": "hello"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            spec = {
                "execution_id": "iex-model-1",
                "entrypoint": "case.json",
                "model_profile": "openwebui-primary",
                "timeout_seconds": 30,
                "max_output_chars": 10000,
                "max_artifacts": 5,
                "max_artifact_bytes": 65536,
                "max_total_artifact_bytes": 131072,
                "artifacts": ["output/model-http-result.json"],
                "network_mode": "system_default",
            }
            args = argparse.Namespace(
                model_profile_dir=profiles,
                allow_model_profile=["openwebui-primary"],
            )
            captured = {}

            def fake_urlopen(req, timeout):
                captured["authorization"] = req.get_header("Authorization")
                captured["timeout"] = timeout
                return FakeResponse()

            with patch("worker_agent.urllib.request.urlopen", side_effect=fake_urlopen):
                receipt = worker_agent._execute_model_http(
                    args=args,
                    spec=spec,
                    workspace=workspace,
                    repository="tcjj3/demo",
                    commit="a" * 40,
                )

            self.assertEqual(captured["authorization"], f"Bearer {secret}")
            self.assertEqual(receipt["status"], "succeeded")
            self.assertEqual(receipt["environment"]["model_profile"], "openwebui-primary")
            self.assertEqual(receipt["environment"]["model"], "demo-model")
            serialized = json.dumps(receipt)
            self.assertNotIn(secret, serialized)
            artifact = base64.b64decode(
                receipt["artifacts"][0]["content_base64"]
            ).decode("utf-8")
            self.assertNotIn(secret, artifact)
            self.assertIn("hello from model", artifact)
