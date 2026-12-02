#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Mapping


class WorkerGitError(RuntimeError):
    pass


def _read_secret_file(path: Path) -> str:
    if not path.is_file():
        raise WorkerGitError(f"worker token file not found: {path}")
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise WorkerGitError(
                f"worker token file permissions are too broad ({oct(mode)}): {path}; "
                "run chmod 600 before continuing"
            )
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise WorkerGitError("worker token file is empty")
    return value


def _broker_url(base: str, path: str) -> str:
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme != "https" or not parsed.netloc:
        raise WorkerGitError("broker URL must use https://")
    return base.rstrip("/") + path


def _ssl_context(ca_file: Path | None) -> ssl.SSLContext:
    if ca_file is None:
        return ssl.create_default_context()
    if not ca_file.is_file():
        raise WorkerGitError(f"broker CA/certificate file not found: {ca_file}")
    return ssl.create_default_context(cafile=str(ca_file))


def _broker_operation(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    mapping = {
        "/v1/worker/claim": "worker_claim",
        "/v1/worker/renew": "worker_renew",
        "/v1/worker/complete": "worker_complete",
        "/v1/worker/fail": "worker_fail",
        "/v1/github/credentials": "github_credentials",
        "/v1/github/credentials/revoke": "github_credentials_revoke",
    }
    return mapping.get(path, "broker_request")


def _post_json(
    url: str,
    *,
    worker_token: str,
    value: Mapping[str, object],
    context: ssl.SSLContext,
) -> dict:
    body = json.dumps(value, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {worker_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Cache-Control": "no-store",
            "User-Agent": "execution-fabric-bootstrap-worker/0.1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20, context=context) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(detail)
            error = payload.get("error", "http_error")
            safe_detail = payload.get("detail")
        except json.JSONDecodeError:
            error = "http_error"
            safe_detail = None
        suffix = f"/{safe_detail}" if isinstance(safe_detail, str) and safe_detail else ""
        operation = _broker_operation(url)
        raise WorkerGitError(
            f"broker request failed [{operation}] ({exc.code}): "
            f"{error}{suffix}"
        ) from exc
    except urllib.error.URLError as exc:
        raise WorkerGitError(
            f"credential broker connection failed: {exc.reason}"
        ) from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerGitError("credential broker returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise WorkerGitError("credential broker returned invalid response")
    return payload


def request_credential(
    *,
    broker: str,
    context: ssl.SSLContext,
    worker_token: str,
    run_id: str,
    lease_id: str,
    fencing_token: int,
    repository: str,
) -> dict:
    payload = _post_json(
        _broker_url(broker, "/v1/github/credentials"),
        worker_token=worker_token,
        value={
            "run_id": run_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "repository": repository,
        },
        context=context,
    )
    required = ("credential_id", "username", "password", "expires_at", "repository")
    if any(not isinstance(payload.get(key), str) or not payload.get(key) for key in required):
        raise WorkerGitError("credential broker response is missing required fields")
    if payload["repository"] != repository:
        raise WorkerGitError("credential broker returned a credential for another repository")
    return payload


def revoke_credential(
    *,
    broker: str,
    context: ssl.SSLContext,
    worker_token: str,
    credential_id: str,
    run_id: str,
    lease_id: str,
    fencing_token: int,
) -> bool:
    payload = _post_json(
        _broker_url(broker, "/v1/github/credentials/revoke"),
        worker_token=worker_token,
        value={
            "credential_id": credential_id,
            "run_id": run_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
        },
        context=context,
    )
    return payload.get("revoked") is True


def _run_git(
    args: list[str],
    *,
    username: str,
    password: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        raise WorkerGitError("git was not found in PATH")
    with tempfile.TemporaryDirectory(prefix="ef-worker-git-") as tmp:
        askpass = Path(tmp) / "askpass.sh"
        askpass.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  *Username*) printf \'%s\\n\' "$EF_GIT_USERNAME" ;;\n'
            '  *Password*) printf \'%s\\n\' "$EF_GIT_PASSWORD" ;;\n'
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
                "EF_GIT_USERNAME": username,
                "EF_GIT_PASSWORD": password,
            }
        )
        return subprocess.run(
            [git, *args],
            cwd=None if cwd is None else str(cwd),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def _remote(repository: str) -> str:
    parts = repository.split("/")
    if len(parts) != 2 or not all(parts):
        raise WorkerGitError("repository must use owner/name form")
    return f"https://github.com/{parts[0]}/{parts[1]}.git"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Use a lease-bound EF Broker credential for one Git operation."
    )
    parser.add_argument("--broker", required=True, help="https:// EF credential broker")
    parser.add_argument("--ca-file", type=Path, help="optional private CA/self-signed broker cert")
    parser.add_argument("--worker-token-file", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--lease-id", required=True)
    parser.add_argument("--fencing-token", required=True, type=int)
    parser.add_argument("--repo", required=True, help="owner/name")

    sub = parser.add_subparsers(dest="command", required=True)

    clone = sub.add_parser("clone")
    clone.add_argument("--dest", required=True, type=Path)
    clone.add_argument("--ref")

    fetch = sub.add_parser("fetch")
    fetch.add_argument("--repo-path", required=True, type=Path)
    fetch.add_argument("--ref")

    sub.add_parser("ls-remote")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    credential: dict | None = None
    worker_token = ""
    context = _ssl_context(args.ca_file)
    try:
        worker_token = _read_secret_file(args.worker_token_file.expanduser())
        credential = request_credential(
            broker=args.broker,
            context=context,
            worker_token=worker_token,
            run_id=args.run_id,
            lease_id=args.lease_id,
            fencing_token=args.fencing_token,
            repository=args.repo,
        )
        remote = _remote(args.repo)

        if args.command == "clone":
            destination = args.dest.expanduser()
            if destination.exists():
                raise WorkerGitError(
                    f"destination already exists; refusing to overwrite: {destination}"
                )
            git_args = ["clone", "--origin", "origin"]
            if args.ref:
                git_args.extend(["--branch", args.ref])
            git_args.extend([remote, str(destination)])
            proc = _run_git(
                git_args,
                username=credential["username"],
                password=credential["password"],
            )
        elif args.command == "fetch":
            repo_path = args.repo_path.expanduser()
            if not (repo_path / ".git").exists():
                raise WorkerGitError(f"not a Git checkout: {repo_path}")
            git_args = ["fetch", "origin"]
            if args.ref:
                git_args.append(args.ref)
            proc = _run_git(
                git_args,
                username=credential["username"],
                password=credential["password"],
                cwd=repo_path,
            )
        else:
            proc = _run_git(
                ["ls-remote", "--heads", remote],
                username=credential["username"],
                password=credential["password"],
            )

        if proc.returncode != 0:
            stderr = proc.stderr[-4000:]
            raise WorkerGitError(f"git {args.command} failed ({proc.returncode}): {stderr}")

        if args.command == "clone":
            origin = subprocess.run(
                ["git", "-C", str(args.dest.expanduser()), "remote", "get-url", "origin"],
                text=True,
                capture_output=True,
                check=False,
            )
            if origin.returncode != 0 or origin.stdout.strip() != remote:
                raise WorkerGitError("clone succeeded but persisted origin URL is unexpected")

        print("EF worker Git operation: PASS")
        print(f"operation={args.command}")
        print(f"repository={args.repo}")
        print(f"credential_expires_at={credential['expires_at']}")
        if args.command == "ls-remote":
            heads = [line for line in proc.stdout.splitlines() if line.strip()]
            print(f"heads_visible={len(heads)}")
        return 0
    except WorkerGitError as exc:
        print(f"EF worker Git operation: FAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        if credential is not None and worker_token:
            try:
                revoked = revoke_credential(
                    broker=args.broker,
                    context=context,
                    worker_token=worker_token,
                    credential_id=credential["credential_id"],
                    run_id=args.run_id,
                    lease_id=args.lease_id,
                    fencing_token=args.fencing_token,
                )
                if not revoked:
                    print(
                        "WARNING: broker did not find the credential for early revocation; "
                        "GitHub expiry remains the fallback",
                        file=sys.stderr,
                    )
            except WorkerGitError as exc:
                print(
                    "WARNING: Git operation finished but early credential revocation failed; "
                    f"GitHub expiry remains the fallback: {exc}",
                    file=sys.stderr,
                )


if __name__ == "__main__":
    raise SystemExit(main())
