#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import worker_git


class WorkerAgentError(RuntimeError):
    pass


def claim(
    *,
    broker: str,
    context,
    worker_token: str,
    lease_seconds: int,
) -> dict | None:
    payload = worker_git._post_json(
        worker_git._broker_url(broker, "/v1/worker/claim"),
        worker_token=worker_token,
        value={"lease_seconds": lease_seconds},
        context=context,
    )
    lease = payload.get("lease")
    if lease is None:
        return None
    if not isinstance(lease, dict):
        raise WorkerAgentError("broker returned an invalid lease")
    return lease


def complete(
    *,
    broker: str,
    context,
    worker_token: str,
    lease: dict,
    receipt: dict,
) -> bool:
    payload = worker_git._post_json(
        worker_git._broker_url(broker, "/v1/worker/complete"),
        worker_token=worker_token,
        value={
            "run_id": lease["run_id"],
            "lease_id": lease["lease_id"],
            "fencing_token": lease["fencing_token"],
            "receipt": receipt,
        },
        context=context,
    )
    return payload.get("completed") is True


def fail(
    *,
    broker: str,
    context,
    worker_token: str,
    lease: dict,
    failure: dict,
    requeue: bool,
) -> bool:
    payload = worker_git._post_json(
        worker_git._broker_url(broker, "/v1/worker/fail"),
        worker_token=worker_token,
        value={
            "run_id": lease["run_id"],
            "lease_id": lease["lease_id"],
            "fencing_token": lease["fencing_token"],
            "failure": failure,
            "requeue": requeue,
        },
        context=context,
    )
    return payload.get("failed") is True


def _source_from_lease(lease: dict) -> tuple[str, str]:
    try:
        source = lease["request"]["source"]
    except (KeyError, TypeError) as exc:
        raise WorkerAgentError("lease does not contain a source descriptor") from exc
    if not isinstance(source, dict) or source.get("kind") != "git":
        raise WorkerAgentError("worker agent only handles source.kind=git")
    repository = source.get("repository")
    revision = source.get("revision") or "main"
    if not isinstance(repository, str) or "/" not in repository:
        raise WorkerAgentError("lease Git source has invalid repository")
    if not isinstance(revision, str) or not revision:
        raise WorkerAgentError("lease Git source has invalid revision")
    return repository, revision


def _safe_destination(root: Path, repository: str) -> Path:
    owner, name = repository.split("/", 1)
    for value in (owner, name):
        if value in {"", ".", ".."} or "/" in value or "\\" in value:
            raise WorkerAgentError("unsafe repository path component")
    return root / owner / name


def _git_materialize(
    *,
    repository: str,
    revision: str,
    destination: Path,
    username: str,
    password: str,
) -> str:
    remote = worker_git._remote(repository)
    created = False
    if destination.exists() and not (destination / ".git").is_dir():
        raise WorkerAgentError(
            f"destination exists but is not a Git checkout: {destination}"
        )
    try:
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.mkdir()
            created = True
            init = subprocess.run(
                ["git", "init", "-q", str(destination)],
                text=True,
                capture_output=True,
                check=False,
            )
            if init.returncode != 0:
                raise WorkerAgentError(f"git init failed: {init.stderr[-2000:]}")
            remote_add = subprocess.run(
                ["git", "-C", str(destination), "remote", "add", "origin", remote],
                text=True,
                capture_output=True,
                check=False,
            )
            if remote_add.returncode != 0:
                raise WorkerAgentError(
                    f"git remote add failed: {remote_add.stderr[-2000:]}"
                )
        else:
            current = subprocess.run(
                ["git", "-C", str(destination), "remote", "get-url", "origin"],
                text=True,
                capture_output=True,
                check=False,
            )
            if current.returncode != 0 or current.stdout.strip() != remote:
                raise WorkerAgentError("existing checkout has unexpected origin URL")

        fetched = worker_git._run_git(
            ["fetch", "--force", "origin", revision],
            username=username,
            password=password,
            cwd=destination,
        )
        if fetched.returncode != 0:
            raise WorkerAgentError(f"git fetch failed: {fetched.stderr[-3000:]}")

        checkout = subprocess.run(
            ["git", "-C", str(destination), "checkout", "--detach", "--force", "FETCH_HEAD"],
            text=True,
            capture_output=True,
            check=False,
        )
        if checkout.returncode != 0:
            raise WorkerAgentError(
                f"git checkout failed: {checkout.stderr[-3000:]}"
            )
        resolved = subprocess.run(
            ["git", "-C", str(destination), "rev-parse", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
        )
        if resolved.returncode != 0:
            raise WorkerAgentError("unable to resolve materialized commit")
        return resolved.stdout.strip()
    except Exception:
        if created:
            shutil.rmtree(destination, ignore_errors=True)
        raise


def run_once(args: argparse.Namespace) -> bool:
    context = worker_git._ssl_context(args.ca_file)
    worker_token = worker_git._read_secret_file(args.worker_token_file.expanduser())
    lease = claim(
        broker=args.broker,
        context=context,
        worker_token=worker_token,
        lease_seconds=args.lease_seconds,
    )
    if lease is None:
        print("EF worker agent: IDLE")
        return False

    credential = None
    try:
        repository, revision = _source_from_lease(lease)
        destination = _safe_destination(args.dest_root.expanduser(), repository)
        credential = worker_git.request_credential(
            broker=args.broker,
            context=context,
            worker_token=worker_token,
            run_id=str(lease["run_id"]),
            lease_id=str(lease["lease_id"]),
            fencing_token=int(lease["fencing_token"]),
            repository=repository,
        )
        commit = _git_materialize(
            repository=repository,
            revision=revision,
            destination=destination,
            username=str(credential["username"]),
            password=str(credential["password"]),
        )
        receipt = {
            "status": "succeeded",
            "operation": "git_materialize",
            "repository": repository,
            "revision": revision,
            "commit": commit,
            "path": str(destination),
        }
        if not complete(
            broker=args.broker,
            context=context,
            worker_token=worker_token,
            lease=lease,
            receipt=receipt,
        ):
            raise WorkerAgentError("broker rejected run completion")
        print("EF worker agent: PASS")
        print(f"run_id={lease['run_id']}")
        print(f"repository={repository}")
        print(f"revision={revision}")
        print(f"commit={commit}")
        print(f"destination={destination}")
        return True
    except Exception as exc:
        try:
            fail(
                broker=args.broker,
                context=context,
                worker_token=worker_token,
                lease=lease,
                failure={"stage": "git_materialize", "error": str(exc)[-1000:]},
                requeue=args.requeue_on_failure,
            )
        except Exception:
            pass
        raise
    finally:
        if credential is not None:
            try:
                worker_git.revoke_credential(
                    broker=args.broker,
                    context=context,
                    worker_token=worker_token,
                    credential_id=str(credential["credential_id"]),
                    run_id=str(lease["run_id"]),
                    lease_id=str(lease["lease_id"]),
                    fencing_token=int(lease["fencing_token"]),
                )
            except Exception as exc:
                print(
                    "WARNING: early credential revocation failed; GitHub expiry "
                    f"remains fallback: {exc}",
                    file=sys.stderr,
                )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Poll EF Core, claim Git source tasks, and materialize them safely."
    )
    parser.add_argument("--broker", required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--worker-token-file", required=True, type=Path)
    parser.add_argument("--dest-root", type=Path, default=Path.home() / "ef-sources")
    parser.add_argument("--lease-seconds", type=int, default=900)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--idle-sleep", type=float, default=10.0)
    parser.add_argument("--requeue-on-failure", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.lease_seconds <= 0 or args.lease_seconds > 86400:
        raise SystemExit("--lease-seconds must be in 1..86400")
    try:
        if not args.loop:
            try:
                run_once(args)
                return 0
            except Exception as exc:
                print(f"EF worker agent: FAIL: {exc}", file=sys.stderr)
                return 1
        while True:
            try:
                did_work = run_once(args)
            except Exception as exc:
                print(f"EF worker agent: FAIL: {exc}", file=sys.stderr)
                time.sleep(args.idle_sleep)
                continue
            if not did_work:
                time.sleep(args.idle_sleep)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
