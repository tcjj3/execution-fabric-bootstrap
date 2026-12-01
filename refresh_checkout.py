#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

import bootstrap


class RefreshError(RuntimeError):
    pass


def _run_checked(
    command: list[str],
    *,
    run: Callable[..., subprocess.CompletedProcess[str]],
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = run(
        command,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr[-3000:] if isinstance(proc.stderr, str) else ""
        raise RefreshError(
            f"command failed ({proc.returncode}): {' '.join(command)}: {stderr}"
        )
    return proc


def refresh_checkout(
    *,
    repository: str,
    checkout: Path,
    git_ref: str,
    token: str,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    owner, name = bootstrap._normalize_repository(repository)
    checkout = checkout.expanduser().resolve()
    if not (checkout / ".git").is_dir():
        raise RefreshError(f"checkout is not a Git working tree: {checkout}")
    if not git_ref or any(ch.isspace() for ch in git_ref):
        raise RefreshError("git_ref must be a non-empty branch name without whitespace")

    git = bootstrap._require_tool("git")
    expected_remote = f"https://github.com/{owner}/{name}.git"

    remote = _run_checked(
        [git, "-C", str(checkout), "remote", "get-url", "origin"],
        run=run,
    ).stdout.strip()
    if remote != expected_remote:
        raise RefreshError(
            f"origin must be the clean expected HTTPS URL; got: {remote}"
        )
    if token and token in remote:
        raise RefreshError("installation token leaked into Git remote URL")

    status = _run_checked(
        [git, "-C", str(checkout), "status", "--porcelain"],
        run=run,
    ).stdout
    if status.strip():
        raise RefreshError("working tree is not clean; refusing to refresh")

    branch = _run_checked(
        [git, "-C", str(checkout), "symbolic-ref", "--quiet", "--short", "HEAD"],
        run=run,
    ).stdout.strip()
    if branch != git_ref:
        raise RefreshError(
            f"current branch {branch!r} does not match requested ref {git_ref!r}"
        )

    with tempfile.TemporaryDirectory(prefix="ef-refresh-") as tmp:
        askpass = Path(tmp) / "askpass.sh"
        askpass.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  *Username*) printf '%s\\n' 'x-access-token' ;;\n"
            '  *Password*) printf \'%s\\n\' "$EF_BOOTSTRAP_GITHUB_TOKEN" ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        askpass.chmod(0o700)

        env = os.environ.copy()
        env.update(
            {
                "GIT_ASKPASS": str(askpass),
                "GIT_TERMINAL_PROMPT": "0",
                "EF_BOOTSTRAP_GITHUB_TOKEN": token,
            }
        )
        _run_checked(
            [
                git,
                "-C",
                str(checkout),
                "fetch",
                "--no-tags",
                "origin",
                f"refs/heads/{git_ref}:refs/remotes/origin/{git_ref}",
            ],
            run=run,
            env=env,
        )

    _run_checked(
        [
            git,
            "-C",
            str(checkout),
            "merge",
            "--ff-only",
            f"refs/remotes/origin/{git_ref}",
        ],
        run=run,
    )

    head = _run_checked(
        [git, "-C", str(checkout), "rev-parse", "HEAD"],
        run=run,
    ).stdout.strip()
    if not head:
        raise RefreshError("refresh completed but HEAD could not be verified")
    return head


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Safely fast-forward an existing private checkout using a "
            "single-repository, contents:read GitHub App token."
        )
    )
    parser.add_argument(
        "--issuer",
        "--client-id",
        "--app-id",
        dest="issuer",
        required=True,
        help="GitHub App Client ID or App ID",
    )
    parser.add_argument("--installation-id", required=True, type=int)
    parser.add_argument("--key", required=True, type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--ref", default="main")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = ""
    try:
        bootstrap._require_tool("git")
        key = args.key.expanduser().resolve()
        app_jwt = bootstrap.build_app_jwt(args.issuer, key)
        token, expires_at = bootstrap.issue_installation_token(
            app_jwt=app_jwt,
            installation_id=args.installation_id,
            repository=args.repo,
        )
        head = refresh_checkout(
            repository=args.repo,
            checkout=args.checkout,
            git_ref=args.ref,
            token=token,
        )
        print("Execution Fabric refresh: PASS")
        print(f"repository={args.repo}")
        print("permissions=contents:read")
        print(f"token_expires_at={expires_at}")
        print(f"checkout={args.checkout.expanduser().resolve()}")
        print(f"head={head}")
        return 0
    except (bootstrap.BootstrapError, RefreshError) as exc:
        print(f"Execution Fabric refresh: FAIL: {exc}", file=os.sys.stderr)
        return 1
    finally:
        if token:
            try:
                bootstrap.revoke_installation_token(token)
            except bootstrap.BootstrapError as exc:
                print(
                    "WARNING: refresh completed/failed but token revocation also "
                    f"failed; token will expire automatically: {exc}",
                    file=os.sys.stderr,
                )


if __name__ == "__main__":
    raise SystemExit(main())
