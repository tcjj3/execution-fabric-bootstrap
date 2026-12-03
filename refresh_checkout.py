#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import tempfile
from pathlib import Path

import bootstrap


class RefreshError(RuntimeError):
    pass


def _run(command: list[str], *, env=None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(command, env=env, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RefreshError(
            f"command failed ({proc.returncode}): {' '.join(command)}: {proc.stderr[-3000:]}"
        )
    return proc


def refresh_checkout(
    *, repository: str, checkout: Path, git_ref: str, token: str
) -> str:
    owner, name = bootstrap._normalize_repository(repository)
    checkout = checkout.expanduser().resolve()
    if not (checkout / ".git").is_dir():
        raise RefreshError(f"not a Git working tree: {checkout}")

    git = bootstrap._require_tool("git")
    expected = f"https://github.com/{owner}/{name}.git"
    remote = _run([git, "-C", str(checkout), "remote", "get-url", "origin"]).stdout.strip()
    if remote != expected:
        raise RefreshError(f"unexpected origin: {remote}")

    if _run([git, "-C", str(checkout), "status", "--porcelain"]).stdout.strip():
        raise RefreshError("working tree is not clean")

    branch = _run(
        [git, "-C", str(checkout), "symbolic-ref", "--quiet", "--short", "HEAD"]
    ).stdout.strip()
    if branch != git_ref:
        raise RefreshError(f"current branch {branch!r} != requested {git_ref!r}")

    with tempfile.TemporaryDirectory(prefix="ef-refresh-") as tmp:
        env = bootstrap._git_env(token, tmp)
        _run(
            [
                git, "-C", str(checkout), "fetch", "--no-tags", "origin",
                f"refs/heads/{git_ref}:refs/remotes/origin/{git_ref}",
            ],
            env=env,
        )

    _run([git, "-C", str(checkout), "merge", "--ff-only", f"origin/{git_ref}"])
    return _run([git, "-C", str(checkout), "rev-parse", "HEAD"]).stdout.strip()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Fast-forward a checkout using the installed GitHub App's permissions."
    )
    p.add_argument("--issuer", "--client-id", "--app-id", dest="issuer", required=True)
    p.add_argument("--installation-id", required=True, type=int)
    p.add_argument("--key", required=True, type=Path)
    p.add_argument("--repo", required=True)
    p.add_argument("--checkout", required=True, type=Path)
    p.add_argument("--ref", default="main")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        jwt = bootstrap.build_app_jwt(args.issuer, args.key.expanduser().resolve())
        token, expires_at = bootstrap.issue_installation_token(
            app_jwt=jwt, installation_id=args.installation_id
        )
        head = refresh_checkout(
            repository=args.repo,
            checkout=args.checkout,
            git_ref=args.ref,
            token=token,
        )
        print("refresh: PASS")
        print(f"repository={args.repo}")
        print(f"head={head}")
        print(f"token_expires_at={expires_at}")
        print("authority=github_app_installation")
        return 0
    except (bootstrap.BootstrapError, RefreshError) as exc:
        print(f"refresh: FAIL: {exc}", file=__import__("sys").stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
