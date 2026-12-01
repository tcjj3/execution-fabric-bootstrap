from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import refresh_checkout


class RefreshCheckoutTests(unittest.TestCase):
    def fake_tree(self, root: Path) -> Path:
        checkout = root / "ExecutionFabric"
        (checkout / ".git").mkdir(parents=True)
        return checkout

    def test_refresh_uses_transient_askpass_and_ff_only(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            checkout = self.fake_tree(Path(tmp))

            def run(command, **kwargs):
                calls.append((command, kwargs))
                joined = " ".join(command)
                if "remote get-url origin" in joined:
                    out = "https://github.com/tcjj3/ExecutionFabric.git\n"
                elif "status --porcelain" in joined:
                    out = ""
                elif "symbolic-ref --quiet --short HEAD" in joined:
                    out = "main\n"
                elif " fetch " in f" {joined} ":
                    env = kwargs["env"]
                    self.assertEqual(env["EF_BOOTSTRAP_GITHUB_TOKEN"], "secret")
                    self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                    askpass = Path(env["GIT_ASKPASS"])
                    self.assertTrue(askpass.exists())
                    self.assertEqual(stat.S_IMODE(askpass.stat().st_mode), 0o700)
                    self.assertNotIn("secret", joined)
                    out = ""
                elif "merge --ff-only" in joined:
                    out = ""
                elif "rev-parse HEAD" in joined:
                    out = "a" * 40 + "\n"
                else:
                    self.fail(f"unexpected command: {command}")
                return subprocess.CompletedProcess(command, 0, out, "")

            with patch.object(
                refresh_checkout.bootstrap,
                "_require_tool",
                side_effect=lambda n: n,
            ):
                head = refresh_checkout.refresh_checkout(
                    repository="tcjj3/ExecutionFabric",
                    checkout=checkout,
                    git_ref="main",
                    token="secret",
                    run=run,
                )

        self.assertEqual(head, "a" * 40)
        fetch = [c for c, _ in calls if "fetch" in c][0]
        self.assertEqual(
            fetch[-2:],
            ["origin", "refs/heads/main:refs/remotes/origin/main"],
        )
        merge = [c for c, _ in calls if "merge" in c][0]
        self.assertIn("--ff-only", merge)

    def test_dirty_checkout_is_refused_before_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = self.fake_tree(Path(tmp))

            def run(command, **kwargs):
                joined = " ".join(command)
                if "remote get-url origin" in joined:
                    out = "https://github.com/tcjj3/ExecutionFabric.git\n"
                elif "status --porcelain" in joined:
                    out = " M README.md\n"
                else:
                    self.fail("refresh should stop before later git commands")
                return subprocess.CompletedProcess(command, 0, out, "")

            with patch.object(
                refresh_checkout.bootstrap,
                "_require_tool",
                side_effect=lambda n: n,
            ):
                with self.assertRaises(refresh_checkout.RefreshError):
                    refresh_checkout.refresh_checkout(
                        repository="tcjj3/ExecutionFabric",
                        checkout=checkout,
                        git_ref="main",
                        token="secret",
                        run=run,
                    )

    def test_wrong_remote_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = self.fake_tree(Path(tmp))

            def run(command, **kwargs):
                return subprocess.CompletedProcess(
                    command,
                    0,
                    "https://github.com/tcjj3/Other.git\n",
                    "",
                )

            with patch.object(
                refresh_checkout.bootstrap,
                "_require_tool",
                side_effect=lambda n: n,
            ):
                with self.assertRaises(refresh_checkout.RefreshError):
                    refresh_checkout.refresh_checkout(
                        repository="tcjj3/ExecutionFabric",
                        checkout=checkout,
                        git_ref="main",
                        token="secret",
                        run=run,
                    )

    def test_wrong_branch_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = self.fake_tree(Path(tmp))

            def run(command, **kwargs):
                joined = " ".join(command)
                if "remote get-url origin" in joined:
                    out = "https://github.com/tcjj3/ExecutionFabric.git\n"
                elif "status --porcelain" in joined:
                    out = ""
                elif "symbolic-ref --quiet --short HEAD" in joined:
                    out = "feature/test\n"
                else:
                    self.fail("refresh should stop before fetch")
                return subprocess.CompletedProcess(command, 0, out, "")

            with patch.object(
                refresh_checkout.bootstrap,
                "_require_tool",
                side_effect=lambda n: n,
            ):
                with self.assertRaises(refresh_checkout.RefreshError):
                    refresh_checkout.refresh_checkout(
                        repository="tcjj3/ExecutionFabric",
                        checkout=checkout,
                        git_ref="main",
                        token="secret",
                        run=run,
                    )

    def test_non_git_checkout_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(refresh_checkout.RefreshError):
                refresh_checkout.refresh_checkout(
                    repository="tcjj3/ExecutionFabric",
                    checkout=Path(tmp),
                    git_ref="main",
                    token="secret",
                )


if __name__ == "__main__":
    unittest.main()
