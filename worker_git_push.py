#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import worker_git


class WorkerGitPushError(RuntimeError):
    pass


def claim_write(
    *,
    broker: str,
    context,
    worker_token: str,
    grant_id: str,
    lease_seconds: int = 900,
) -> dict:
    payload = worker_git._post_json(
        worker_git._broker_url(broker, "/v1/github/write/claim"),
        worker_token=worker_token,
        value={"grant_id": grant_id, "lease_seconds": lease_seconds},
        context=context,
    )
    value = payload.get("write")
    if not isinstance(value, dict):
        raise WorkerGitPushError("broker returned an invalid write grant binding")
    required = (
        "grant_id",
        "repository",
        "source_commit",
        "target_ref",
        "run_id",
        "lease_id",
        "fencing_token",
        "grant_expires_at",
    )
    if any(value.get(name) in {None, ""} for name in required):
        raise WorkerGitPushError("write grant binding is missing required fields")
    if value.get("one_shot") is not True:
        raise WorkerGitPushError("write grant is not one-shot")
    if value.get("force") is not False or value.get("delete") is not False:
        raise WorkerGitPushError("write grant requests forbidden push semantics")
    return value


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=False,
    )


def _verify_local_repo(repo: Path, repository: str, source_commit: str) -> None:
    if not (repo / ".git").exists():
        raise WorkerGitPushError(f"not a Git checkout: {repo}")

    remote = _git(repo, "remote", "get-url", "origin")
    expected = worker_git._remote(repository)
    if remote.returncode != 0 or remote.stdout.strip() != expected:
        raise WorkerGitPushError(
            "local origin must be the approved repository's clean HTTPS URL"
        )

    exists = _git(repo, "cat-file", "-e", f"{source_commit}^{{commit}}")
    if exists.returncode != 0:
        raise WorkerGitPushError("approved source commit is not present locally")
    resolved = _git(repo, "rev-parse", f"{source_commit}^{{commit}}")
    if resolved.returncode != 0 or resolved.stdout.strip().lower() != source_commit.lower():
        raise WorkerGitPushError("local source commit does not match approved commit")


def _nearest_origin_ancestor(repo: Path, source_commit: str) -> str | None:
    refs = _git(
        repo,
        "for-each-ref",
        "--format=%(objectname)",
        "refs/remotes/origin/",
    )
    if refs.returncode != 0:
        return None
    best: tuple[int, str] | None = None
    for candidate in dict.fromkeys(
        line.strip().lower() for line in refs.stdout.splitlines() if line.strip()
    ):
        ancestor = _git(repo, "merge-base", "--is-ancestor", candidate, source_commit)
        if ancestor.returncode != 0:
            continue
        distance = _git(repo, "rev-list", "--count", f"{candidate}..{source_commit}")
        if distance.returncode != 0:
            continue
        try:
            count = int(distance.stdout.strip())
        except ValueError:
            continue
        if best is None or count < best[0]:
            best = (count, candidate)
    return None if best is None else best[1]


_GRANT_ID_RE = re.compile(r"^gwg_[A-Za-z0-9_-]+$")


def _bundle_ref(grant_id: str) -> str:
    if not _GRANT_ID_RE.fullmatch(grant_id):
        raise WorkerGitPushError("grant_id is not a canonical EF write grant id")
    return f"refs/ef-write/{grant_id}"


def create_exact_bundle(
    *,
    repo: Path,
    grant_id: str,
    source_commit: str,
    destination: Path,
) -> None:
    temp_ref = _bundle_ref(grant_id)
    updated = _git(repo, "update-ref", temp_ref, source_commit)
    if updated.returncode != 0:
        raise WorkerGitPushError(f"failed to create temporary bundle ref: {updated.stderr[-2000:]}")
    try:
        args = ["bundle", "create", str(destination), temp_ref]
        base = _nearest_origin_ancestor(repo, source_commit)
        if base and base.lower() != source_commit.lower():
            args.append(f"^{base}")
        created = _git(repo, *args)
        if created.returncode != 0:
            raise WorkerGitPushError(f"git bundle create failed: {created.stderr[-3000:]}")
    finally:
        _git(repo, "update-ref", "-d", temp_ref)


def upload_exact_bundle(
    *,
    broker: str,
    context,
    worker_token: str,
    binding: dict,
    bundle: bytes,
) -> dict:
    url = worker_git._broker_url(broker, "/v1/github/write/push")
    request = urllib.request.Request(
        url,
        data=bundle,
        method="POST",
        headers={
            "Authorization": f"Bearer {worker_token}",
            "Content-Type": "application/x-git-bundle",
            "Accept": "application/json",
            "Cache-Control": "no-store",
            "User-Agent": "execution-fabric-write-client/0.1",
            "X-EF-Grant-ID": str(binding["grant_id"]),
            "X-EF-Run-ID": str(binding["run_id"]),
            "X-EF-Lease-ID": str(binding["lease_id"]),
            "X-EF-Fencing-Token": str(binding["fencing_token"]),
            "X-EF-Repository": str(binding["repository"]),
            "X-EF-Source-Commit": str(binding["source_commit"]),
            "X-EF-Target-Ref": str(binding["target_ref"]),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120, context=context) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            error = json.loads(detail).get("error", "http_error")
        except json.JSONDecodeError:
            error = "http_error"
        raise WorkerGitPushError(
            f"write broker request failed ({exc.code}): {error}"
        ) from exc
    except urllib.error.URLError as exc:
        raise WorkerGitPushError(
            f"write broker connection failed: {exc.reason}"
        ) from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerGitPushError("write broker returned invalid JSON") from exc
    if not isinstance(payload, dict) or payload.get("pushed") is not True:
        raise WorkerGitPushError("write broker did not confirm an exact-ref push")
    return payload


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Execute one human-approved EF GitHub push. Repository, commit and "
            "target ref are frozen by the Core-side grant."
        )
    )
    parser.add_argument("--broker", required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--worker-token-file", required=True, type=Path)
    parser.add_argument("--grant-id", required=True)
    parser.add_argument("--repo-path", required=True, type=Path)
    parser.add_argument("--lease-seconds", type=int, default=900)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.lease_seconds <= 30 or args.lease_seconds > 900:
        print("EF GitHub push: FAIL: --lease-seconds must be in 31..900", file=sys.stderr)
        return 2
    try:
        context = worker_git._ssl_context(args.ca_file)
        worker_token = worker_git._read_secret_file(args.worker_token_file.expanduser())
        binding = claim_write(
            broker=args.broker,
            context=context,
            worker_token=worker_token,
            grant_id=args.grant_id,
            lease_seconds=args.lease_seconds,
        )
        repo = args.repo_path.expanduser().resolve()
        _verify_local_repo(
            repo,
            str(binding["repository"]),
            str(binding["source_commit"]),
        )
        with tempfile.TemporaryDirectory(prefix="ef-write-bundle-") as tmp:
            bundle_path = Path(tmp) / "approved.bundle"
            create_exact_bundle(
                repo=repo,
                grant_id=str(binding["grant_id"]),
                source_commit=str(binding["source_commit"]),
                destination=bundle_path,
            )
            result = upload_exact_bundle(
                broker=args.broker,
                context=context,
                worker_token=worker_token,
                binding=binding,
                bundle=bundle_path.read_bytes(),
            )

        print("EF GitHub push: PASS")
        print(f"grant_id={result['grant_id']}")
        print(f"repository={result['repository']}")
        print(f"source_commit={result['source_commit']}")
        print(f"target_ref={result['target_ref']}")
        print(f"credential_revoke_ok={result['credential_revoke_ok']}")
        return 0
    except (WorkerGitPushError, worker_git.WorkerGitError) as exc:
        print(f"EF GitHub push: FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
