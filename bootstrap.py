#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Mapping

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "execution-fabric-bootstrap/0.2"


class BootstrapError(RuntimeError):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _json_b64url(value: Mapping[str, object]) -> str:
    return _b64url(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise BootstrapError(f"required tool not found in PATH: {name}")
    return path


def _normalize_repository(repository: str) -> tuple[str, str]:
    parts = repository.strip().split("/")
    if len(parts) != 2 or not all(parts):
        raise BootstrapError("repository must use owner/name form")
    return parts[0], parts[1]


def build_app_jwt(
    issuer: str,
    private_key: Path,
    *,
    now: int | None = None,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> str:
    if not issuer:
        raise BootstrapError("GitHub App issuer is required")
    if not private_key.is_file():
        raise BootstrapError(f"GitHub App private key not found: {private_key}")

    timestamp = int(time.time() if now is None else now)
    header = _json_b64url({"alg": "RS256", "typ": "JWT"})
    claims = _json_b64url(
        {"iat": timestamp - 60, "exp": timestamp + 540, "iss": str(issuer)}
    )
    signing_input = f"{header}.{claims}".encode("ascii")
    proc = run(
        [_require_tool("openssl"), "dgst", "-sha256", "-sign", str(private_key)],
        input=signing_input,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise BootstrapError(
            "openssl failed to sign GitHub App JWT: "
            + proc.stderr.decode(errors="replace")[-2000:]
        )
    return f"{header}.{claims}.{_b64url(proc.stdout)}"


def _request_json(request: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[-2000:]
        raise BootstrapError(f"GitHub API failed ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise BootstrapError(f"GitHub API failed: {exc.reason}") from exc
    try:
        value = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BootstrapError("GitHub API returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise BootstrapError("GitHub API returned invalid response")
    return value


def issue_installation_token(*, app_jwt: str, installation_id: int) -> tuple[str, str]:
    if installation_id <= 0:
        raise BootstrapError("installation ID must be positive")
    request = urllib.request.Request(
        f"{API_BASE}/app/installations/{installation_id}/access_tokens",
        data=b"{}",
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {app_jwt}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        },
    )
    payload = _request_json(request)
    token = payload.get("token")
    expires_at = payload.get("expires_at")
    if not isinstance(token, str) or not token:
        raise BootstrapError("GitHub response did not contain a token")
    return token, str(expires_at or "")


def _git_env(token: str, tmp: str) -> dict[str, str]:
    askpass = Path(tmp) / "askpass.sh"
    askpass.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  *Username*) printf '%s\\n' 'x-access-token' ;;\n"
        "  *Password*) printf '%s\\n' \"$EF_GITHUB_TOKEN\" ;;\n"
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
            "EF_GITHUB_TOKEN": token,
        }
    )
    return env


def clone_repository(
    *,
    repository: str,
    destination: Path,
    token: str,
    git_ref: str | None = None,
) -> None:
    owner, name = _normalize_repository(repository)
    if destination.exists():
        raise BootstrapError(f"destination already exists: {destination}")
    remote = f"https://github.com/{owner}/{name}.git"
    command = [_require_tool("git"), "clone", "--origin", "origin"]
    if git_ref:
        command.extend(["--branch", git_ref])
    command.extend([remote, str(destination)])

    with tempfile.TemporaryDirectory(prefix="ef-bootstrap-") as tmp:
        proc = subprocess.run(
            command,
            env=_git_env(token, tmp),
            text=True,
            capture_output=True,
            check=False,
        )
    if proc.returncode != 0:
        shutil.rmtree(destination, ignore_errors=True)
        raise BootstrapError(f"git clone failed ({proc.returncode}): {proc.stderr[-4000:]}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Clone a repository using the permissions of an installed GitHub App."
    )
    p.add_argument("--issuer", "--client-id", "--app-id", dest="issuer", required=True)
    p.add_argument("--installation-id", required=True, type=int)
    p.add_argument("--key", required=True, type=Path)
    p.add_argument("--repo", required=True)
    p.add_argument("--dest", required=True, type=Path)
    p.add_argument("--ref")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        _require_tool("openssl")
        _require_tool("git")
        jwt = build_app_jwt(args.issuer, args.key.expanduser().resolve())
        token, expires_at = issue_installation_token(
            app_jwt=jwt, installation_id=args.installation_id
        )
        clone_repository(
            repository=args.repo,
            destination=args.dest.expanduser().resolve(),
            token=token,
            git_ref=args.ref,
        )
        print("bootstrap: PASS")
        print(f"repository={args.repo}")
        print(f"destination={args.dest.expanduser().resolve()}")
        print(f"token_expires_at={expires_at}")
        print("authority=github_app_installation")
        return 0
    except BootstrapError as exc:
        print(f"bootstrap: FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
