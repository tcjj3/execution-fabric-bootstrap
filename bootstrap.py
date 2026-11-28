#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Mapping

API_BASE = "https://api.github.com"
API_VERSION = "2026-03-10"
USER_AGENT = "execution-fabric-bootstrap/0.1"


class BootstrapError(RuntimeError):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _json_b64url(value: Mapping[str, object]) -> str:
    return _b64url(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise BootstrapError(f"required tool not found in PATH: {name}")
    return path


def _normalize_repository(repository: str) -> tuple[str, str]:
    parts = repository.strip().split("/")
    if len(parts) != 2 or not all(parts):
        raise BootstrapError(
            "repository must use owner/name form, for example tcjj3/ExecutionFabric"
        )
    owner, name = parts
    if any(ch.isspace() for ch in owner + name):
        raise BootstrapError("repository owner/name may not contain whitespace")
    return owner, name


def _check_private_key(path: Path) -> None:
    if not path.is_file():
        raise BootstrapError(f"GitHub App private key not found: {path}")
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise BootstrapError(
                f"private key permissions are too broad ({oct(mode)}): {path}; "
                "run chmod 600 on the key before continuing"
            )


def build_app_jwt(
    issuer: str,
    private_key: Path,
    *,
    now: int | None = None,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> str:
    if not issuer:
        raise BootstrapError("GitHub App issuer (Client ID or App ID) is required")
    _check_private_key(private_key)
    timestamp = int(time.time() if now is None else now)
    header = _json_b64url({"alg": "RS256", "typ": "JWT"})
    claims = _json_b64url(
        {
            "iat": timestamp - 60,
            "exp": timestamp + 540,
            "iss": str(issuer),
        }
    )
    signing_input = f"{header}.{claims}".encode("ascii")

    openssl = _require_tool("openssl")
    proc = run(
        [openssl, "dgst", "-sha256", "-sign", str(private_key)],
        input=signing_input,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace")[-2000:]
        raise BootstrapError(f"openssl failed to sign GitHub App JWT: {stderr}")
    return f"{header}.{claims}.{_b64url(proc.stdout)}"


def _request_json(
    request: urllib.request.Request,
    *,
    opener: Callable[..., object] = urllib.request.urlopen,
) -> dict:
    try:
        response = opener(request, timeout=20)
        if hasattr(response, "__enter__"):
            with response as stream:
                raw = stream.read()
        else:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[-2000:]
        raise BootstrapError(
            f"GitHub API request failed ({exc.code}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise BootstrapError(f"GitHub API request failed: {exc.reason}") from exc

    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BootstrapError("GitHub API returned a non-JSON response") from exc
    if not isinstance(value, dict):
        raise BootstrapError("GitHub API returned an invalid JSON response")
    return value


def issue_installation_token(
    *,
    app_jwt: str,
    installation_id: int,
    repository: str,
    opener: Callable[..., object] = urllib.request.urlopen,
) -> tuple[str, str]:
    if installation_id <= 0:
        raise BootstrapError("installation ID must be positive")
    _owner, repo_name = _normalize_repository(repository)
    body = json.dumps(
        {
            "repositories": [repo_name],
            "permissions": {"contents": "read"},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{API_BASE}/app/installations/{installation_id}/access_tokens",
        data=body,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {app_jwt}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        },
    )
    payload = _request_json(request, opener=opener)
    token = payload.get("token")
    expires_at = payload.get("expires_at")
    if not isinstance(token, str) or not token:
        raise BootstrapError("GitHub token response did not contain a token")
    if not isinstance(expires_at, str) or not expires_at:
        raise BootstrapError("GitHub token response did not contain expires_at")
    return token, expires_at


def revoke_installation_token(
    token: str,
    *,
    opener: Callable[..., object] = urllib.request.urlopen,
) -> None:
    if not token:
        return
    request = urllib.request.Request(
        f"{API_BASE}/installation/token",
        method="DELETE",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        },
    )
    try:
        response = opener(request, timeout=20)
        if hasattr(response, "__enter__"):
            with response as stream:
                stream.read()
        else:
            response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[-2000:]
        raise BootstrapError(
            f"GitHub token revocation failed ({exc.code}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise BootstrapError(
            f"GitHub token revocation failed: {exc.reason}"
        ) from exc


def clone_repository(
    *,
    repository: str,
    destination: Path,
    token: str,
    git_ref: str | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    owner, name = _normalize_repository(repository)
    if destination.exists():
        raise BootstrapError(
            f"destination already exists; refusing to overwrite it: {destination}"
        )
    git = _require_tool("git")
    remote = f"https://github.com/{owner}/{name}.git"

    with tempfile.TemporaryDirectory(prefix="ef-bootstrap-") as tmp:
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
        command = [git, "clone", "--origin", "origin"]
        if git_ref:
            command.extend(["--branch", git_ref])
        command.extend([remote, str(destination)])
        proc = run(
            command,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            shutil.rmtree(destination, ignore_errors=True)
            stderr = proc.stderr[-4000:]
            raise BootstrapError(f"git clone failed ({proc.returncode}): {stderr}")

    remote_url = run(
        [git, "-C", str(destination), "remote", "get-url", "origin"],
        text=True,
        capture_output=True,
        check=False,
    )
    if remote_url.returncode != 0:
        raise BootstrapError("clone succeeded but origin URL could not be verified")
    if token in remote_url.stdout:
        raise BootstrapError("installation token leaked into Git remote URL")
    if remote_url.stdout.strip() != remote:
        raise BootstrapError(
            f"unexpected origin URL after clone: {remote_url.stdout.strip()}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Bootstrap a private Execution Fabric repository with a "
            "repo-scoped, read-only GitHub App installation token."
        )
    )
    parser.add_argument(
        "--issuer",
        "--client-id",
        "--app-id",
        dest="issuer",
        required=True,
        help="GitHub App Client ID (recommended by GitHub) or App ID",
    )
    parser.add_argument(
        "--installation-id",
        required=True,
        type=int,
        help="GitHub App installation ID",
    )
    parser.add_argument(
        "--key",
        required=True,
        type=Path,
        help="path to the GitHub App private .pem key (chmod 600)",
    )
    parser.add_argument(
        "--repo",
        default="tcjj3/ExecutionFabric",
        help="private repository in owner/name form",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=Path("ExecutionFabric"),
        help="destination directory; must not already exist",
    )
    parser.add_argument(
        "--ref",
        help="optional branch or tag to clone",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = ""
    expires_at = ""
    try:
        _require_tool("python3")
        _require_tool("openssl")
        _require_tool("git")
        owner, name = _normalize_repository(args.repo)
        key = args.key.expanduser().resolve()
        destination = args.dest.expanduser().resolve()

        app_jwt = build_app_jwt(args.issuer, key)
        token, expires_at = issue_installation_token(
            app_jwt=app_jwt,
            installation_id=args.installation_id,
            repository=args.repo,
        )
        clone_repository(
            repository=args.repo,
            destination=destination,
            token=token,
            git_ref=args.ref,
        )
        print("Execution Fabric bootstrap: PASS")
        print(f"repository={owner}/{name}")
        print("permissions=contents:read")
        print(f"token_expires_at={expires_at}")
        print(f"destination={destination}")
        return 0
    except BootstrapError as exc:
        print(f"Execution Fabric bootstrap: FAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        if token:
            try:
                revoke_installation_token(token)
            except BootstrapError as exc:
                print(
                    "WARNING: bootstrap completed/failed but token revocation also "
                    f"failed; token will expire automatically: {exc}",
                    file=sys.stderr,
                )


if __name__ == "__main__":
    raise SystemExit(main())
