#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

import worker_git
from model_proxy import LeaseModelProxy


class WorkerAgentError(RuntimeError):
    pass


_EXEC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_MODEL_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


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


def renew(
    *,
    broker: str,
    context,
    worker_token: str,
    lease: dict,
    seconds: int,
) -> bool:
    payload = worker_git._post_json(
        worker_git._broker_url(broker, "/v1/worker/renew"),
        worker_token=worker_token,
        value={
            "run_id": lease["run_id"],
            "lease_id": lease["lease_id"],
            "fencing_token": lease["fencing_token"],
            "seconds": seconds,
        },
        context=context,
    )
    return payload.get("renewed") is True


class _LeaseRenewer:
    def __init__(
        self,
        *,
        broker: str,
        context,
        worker_token: str,
        lease: dict,
        lease_seconds: int,
    ) -> None:
        self.broker = broker
        self.context = context
        self.worker_token = worker_token
        self.lease = lease
        self.lease_seconds = int(lease_seconds)
        self.interval = max(5.0, min(60.0, self.lease_seconds / 3.0))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: Exception | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name=f"ef-lease-renewer-{self.lease.get('run_id', 'unknown')}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, min(5.0, self.interval)))

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                ok = renew(
                    broker=self.broker,
                    context=self.context,
                    worker_token=self.worker_token,
                    lease=self.lease,
                    seconds=self.lease_seconds,
                )
                if not ok:
                    raise WorkerAgentError("broker rejected lease renewal")
            except Exception as exc:
                self.error = exc
                print(
                    f"WARNING: execution lease renewal failed: {exc}",
                    file=sys.stderr,
                )
                return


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
    if not isinstance(repository, str) or not _REPO_RE.fullmatch(repository):
        raise WorkerAgentError("lease Git source has invalid repository")
    if not isinstance(revision, str) or not revision:
        raise WorkerAgentError("lease Git source has invalid revision")
    return repository, revision


def _handler_from_lease(lease: dict) -> str:
    try:
        request = lease["request"]
    except (KeyError, TypeError) as exc:
        raise WorkerAgentError("lease does not contain request") from exc
    if not isinstance(request, dict):
        raise WorkerAgentError("lease request must be an object")

    # Backward compatibility for the original Git materialization worker:
    # historical leases may omit payload entirely. Only that legacy shape is
    # inferred. Interactive execution is never inferred from missing fields.
    if "payload" not in request:
        source = request.get("source")
        if isinstance(source, dict) and source.get("kind") == "git":
            return "source_materialize"
        raise WorkerAgentError("lease does not contain request.payload")

    payload = request["payload"]
    if not isinstance(payload, dict):
        raise WorkerAgentError("request.payload must be an object")
    handler = payload.get("handler")
    if not isinstance(handler, str) or not handler:
        raise WorkerAgentError("request payload has no handler")
    return handler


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


def _relative_path(value: str, *, allow_dot: bool = False) -> str:
    value = value.replace("\\", "/").strip()
    if allow_dot and value in {"", "."}:
        return "."
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts:
        raise WorkerAgentError("interactive execution path must be relative")
    if any(part in {"", ".", "..", ".git"} for part in path.parts):
        raise WorkerAgentError("interactive execution path has forbidden component")
    return path.as_posix()


def _artifact_pattern(value: str) -> str:
    value = value.replace("\\", "/").strip()
    if not value or value.startswith("/"):
        raise WorkerAgentError("artifact pattern must be relative")
    parts = value.split("/")
    if any(part in {"", ".", "..", ".git"} for part in parts):
        raise WorkerAgentError("artifact pattern has forbidden component")
    return value


def _validate_interactive_spec(lease: dict, repository: str, revision: str) -> dict:
    try:
        payload = lease["request"]["payload"]
        spec = payload["spec"]
        expected_sha = payload["spec_sha256"]
    except (KeyError, TypeError) as exc:
        raise WorkerAgentError(
            "interactive_execute lease is missing spec/spec_sha256"
        ) from exc
    if not isinstance(spec, dict) or not isinstance(expected_sha, str):
        raise WorkerAgentError("interactive execution spec is malformed")

    canonical = json.dumps(
        spec,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    actual_sha = hashlib.sha256(canonical).hexdigest()
    if actual_sha != expected_sha:
        raise WorkerAgentError("interactive execution spec_sha256 mismatch")

    if spec.get("protocol_version") != "0.1":
        raise WorkerAgentError("unsupported interactive execution protocol version")
    execution_id = spec.get("execution_id")
    if not isinstance(execution_id, str) or not _EXEC_ID_RE.fullmatch(execution_id):
        raise WorkerAgentError("invalid interactive execution_id")
    if spec.get("source_repository") != repository:
        raise WorkerAgentError("interactive execution source repository mismatch")
    source_commit = str(spec.get("source_commit") or "").lower()
    if (
        len(source_commit) not in {40, 64}
        or not _HEX_RE.fullmatch(source_commit)
        or source_commit != revision.lower()
    ):
        raise WorkerAgentError(
            "interactive execution requires exact source commit matching lease revision"
        )
    runner = spec.get("runner_profile")
    if runner not in {"python", "pytest", "repository_script", "model_http"}:
        raise WorkerAgentError("unsupported interactive runner_profile")
    spec["entrypoint"] = _relative_path(
        str(spec.get("entrypoint") or ""),
        allow_dot=runner == "pytest",
    )
    spec["cwd"] = _relative_path(str(spec.get("cwd", ".")), allow_dot=True)
    network_mode = spec.get("network_mode", "none")
    if network_mode not in {"none", "system_default"}:
        raise WorkerAgentError("unsupported interactive network_mode")
    timeout = int(spec.get("timeout_seconds", 300))
    if timeout <= 0 or timeout > 7200:
        raise WorkerAgentError("interactive timeout_seconds must be in 1..7200")
    spec["timeout_seconds"] = timeout

    args = spec.get("args") or []
    if not isinstance(args, list) or len(args) > 64:
        raise WorkerAgentError("interactive args must be a list of <=64 values")
    spec["args"] = [str(item) for item in args]
    for item in spec["args"]:
        if "\x00" in item or len(item) > 4096:
            raise WorkerAgentError("interactive argument is invalid")

    requirements = spec.get("requirements_path")
    if requirements not in {None, ""}:
        if runner in {"repository_script", "model_http"}:
            raise WorkerAgentError(
                f"{runner} does not accept requirements_path"
            )
        spec["requirements_path"] = _relative_path(str(requirements))
    else:
        spec["requirements_path"] = None

    model_profile = spec.get("model_profile")
    if runner == "model_http":
        if (
            not isinstance(model_profile, str)
            or not _MODEL_PROFILE_RE.fullmatch(model_profile)
        ):
            raise WorkerAgentError(
                "model_http requires a canonical model_profile"
            )
        if network_mode != "system_default":
            raise WorkerAgentError(
                "model_http requires network_mode=system_default"
            )
        if spec["args"]:
            raise WorkerAgentError("model_http does not accept args")
        if spec.get("environment"):
            raise WorkerAgentError(
                "model_http does not accept request environment values"
            )
    elif model_profile not in {None, ""}:
        if (
            not isinstance(model_profile, str)
            or not _MODEL_PROFILE_RE.fullmatch(model_profile)
        ):
            raise WorkerAgentError("model_profile must be canonical")
        if runner not in {"python", "pytest"}:
            raise WorkerAgentError(
                "model_profile proxy is only valid with runner_profile=python or pytest"
            )
        if network_mode != "system_default":
            raise WorkerAgentError(
                "model_profile proxy requires network_mode=system_default"
            )
    spec["model_profile"] = None if model_profile in {None, ""} else str(model_profile)

    artifacts = spec.get("artifacts") or []
    if not isinstance(artifacts, list) or len(artifacts) > 64:
        raise WorkerAgentError("interactive artifacts must contain <=64 patterns")
    spec["artifacts"] = list(
        dict.fromkeys(_artifact_pattern(str(item)) for item in artifacts)
    )

    environment = spec.get("environment") or {}
    if not isinstance(environment, dict) or len(environment) > 64:
        raise WorkerAgentError("interactive environment must be an object")
    clean_env = {}
    for key, value in environment.items():
        key = str(key)
        value = str(value)
        if not _ENV_KEY_RE.fullmatch(key):
            raise WorkerAgentError(f"invalid interactive environment key: {key!r}")
        if key.startswith(("EF_", "GITHUB_", "AWS_", "AZURE_", "GOOGLE_")):
            raise WorkerAgentError(
                f"reserved interactive environment namespace: {key!r}"
            )
        if "\x00" in value or len(value) > 8192:
            raise WorkerAgentError("interactive environment value is invalid")
        clean_env[key] = value
    spec["environment"] = clean_env

    for name, default, low, high in (
        ("max_output_chars", 100000, 1, 500000),
        ("max_artifacts", 20, 1, 100),
        ("max_artifact_bytes", 262144, 1, 4 * 1024 * 1024),
        ("max_total_artifact_bytes", 1048576, 1, 16 * 1024 * 1024),
    ):
        value = int(spec.get(name, default))
        if value < low or value > high:
            raise WorkerAgentError(f"interactive {name} is outside allowed range")
        spec[name] = value
    if spec["max_total_artifact_bytes"] < spec["max_artifact_bytes"]:
        raise WorkerAgentError(
            "max_total_artifact_bytes must be >= max_artifact_bytes"
        )
    return spec


def _export_tracked_snapshot(repo: Path, workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=False)
    prefix = str(workspace.resolve()) + os.sep
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "checkout-index",
            "--all",
            "--force",
            f"--prefix={prefix}",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise WorkerAgentError(
            "unable to export tracked source snapshot: "
            + (proc.stderr or proc.stdout)[-3000:]
        )


def _sandbox_read_paths() -> list[Path]:
    candidates = [
        Path("/usr"),
        Path("/bin"),
        Path("/lib"),
        Path("/lib64"),
        Path("/etc/ld.so.cache"),
        Path("/etc/ssl/certs"),
        Path("/etc/resolv.conf"),
        Path("/etc/hosts"),
        Path("/etc/nsswitch.conf"),
        Path("/etc/localtime"),
        Path("/etc/passwd"),
        Path("/etc/group"),
    ]
    return [path for path in candidates if path.exists()]


def _sandbox_command(
    *,
    bwrap: str,
    workspace: Path,
    cwd: str,
    argv: list[str],
    environment: dict[str, str],
    network_enabled: bool,
) -> list[str]:
    command = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
    ]
    if network_enabled:
        command.append("--share-net")
    command.extend(
        [
            "--dir",
            "/home",
            "--dir",
            "/root",
            "--dir",
            "/tmp",
            "--dir",
            "/run",
            "--dir",
            "/var",
            "--dir",
            "/var/tmp",
            "--dir",
            "/etc",
            "--dir",
            "/workspace",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--setenv",
            "LC_ALL",
            "C.UTF-8",
            "--setenv",
            "HOME",
            "/tmp/ef-home",
            "--setenv",
            "TMPDIR",
            "/tmp",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--setenv",
            "PYTHONUNBUFFERED",
            "1",
            "--dir",
            "/tmp/ef-home",
        ]
    )

    created_dirs = {
        "/home",
        "/root",
        "/tmp",
        "/run",
        "/var",
        "/var/tmp",
        "/etc",
        "/workspace",
    }
    bound_targets: set[str] = set()

    def ensure_parents(target: Path) -> None:
        current = Path(target.anchor)
        for part in target.parts[1:-1]:
            current = current / part
            value = str(current)
            if value not in created_dirs:
                command.extend(["--dir", value])
                created_dirs.add(value)

    for path in _sandbox_read_paths():
        resolved = path.resolve(strict=True)
        target = str(path)
        if target in bound_targets:
            continue
        ensure_parents(Path(target))
        command.extend(["--ro-bind", str(resolved), target])
        bound_targets.add(target)

    command.extend(["--bind", str(workspace.resolve()), "/workspace"])
    for key, value in sorted(environment.items()):
        command.extend(["--setenv", key, value])

    sandbox_cwd = "/workspace" if cwd == "." else f"/workspace/{cwd}"
    command.extend(["--chdir", sandbox_cwd, "--", *argv])
    return command


def _run_sandbox(
    *,
    bwrap: str,
    workspace: Path,
    cwd: str,
    argv: list[str],
    environment: dict[str, str],
    network_enabled: bool,
    timeout_seconds: int,
) -> tuple[int | None, bool, str, str]:
    command = _sandbox_command(
        bwrap=bwrap,
        workspace=workspace,
        cwd=cwd,
        argv=argv,
        environment=environment,
        network_enabled=network_enabled,
    )
    try:
        proc = subprocess.run(
            command,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
            env={
                "PATH": os.environ.get(
                    "PATH",
                    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                ),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "HOME": "/nonexistent",
                "TMPDIR": "/tmp",
            },
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return None, True, stdout, stderr
    return proc.returncode, False, proc.stdout or "", proc.stderr or ""


def _prepare_python_runtime(
    *,
    spec: dict,
    workspace: Path,
    bwrap: str,
    network_enabled: bool,
    allow_python_deps: bool,
) -> str:
    requirements = spec.get("requirements_path")
    if requirements is None:
        return "/usr/bin/python3"

    if not allow_python_deps:
        raise WorkerAgentError(
            "interactive requirements_path requires --allow-python-deps"
        )
    requirements_path = workspace / str(requirements)
    if not requirements_path.is_file():
        raise WorkerAgentError("interactive requirements_path is missing")

    code, timed_out, stdout, stderr = _run_sandbox(
        bwrap=bwrap,
        workspace=workspace,
        cwd=".",
        argv=["/usr/bin/python3", "-m", "venv", "/workspace/.ef-venv"],
        environment={},
        network_enabled=False,
        timeout_seconds=min(spec["timeout_seconds"], 300),
    )
    if timed_out or code != 0:
        raise WorkerAgentError(
            "interactive Python venv creation failed: "
            + (stderr or stdout)[-3000:]
        )

    code, timed_out, stdout, stderr = _run_sandbox(
        bwrap=bwrap,
        workspace=workspace,
        cwd=".",
        argv=[
            "/workspace/.ef-venv/bin/python",
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "-r",
            f"/workspace/{requirements}",
        ],
        environment={},
        network_enabled=network_enabled,
        timeout_seconds=min(spec["timeout_seconds"], 1800),
    )
    if timed_out or code != 0:
        raise WorkerAgentError(
            "interactive Python dependency installation failed: "
            + (stderr or stdout)[-4000:]
        )
    return "/workspace/.ef-venv/bin/python"



def _load_model_profile(args: argparse.Namespace, name: str) -> dict:
    if not _MODEL_PROFILE_RE.fullmatch(name):
        raise WorkerAgentError("invalid model profile name")
    allowed = set(getattr(args, "allow_model_profile", None) or [])
    if name not in allowed:
        raise WorkerAgentError("model profile is not allowed on this worker")
    root = getattr(args, "model_profile_dir", None)
    if root is None:
        raise WorkerAgentError("model profile directory is not configured")
    root = Path(root).expanduser().resolve(strict=True)
    path = root / f"{name}.json"
    if path.is_symlink():
        raise WorkerAgentError("model profile must not be a symlink")
    resolved = path.resolve(strict=True)
    if resolved.parent != root:
        raise WorkerAgentError("model profile escaped configured directory")
    st = resolved.stat()
    if st.st_uid != os.geteuid():
        raise WorkerAgentError("model profile must be owned by the worker user")
    mode = st.st_mode & 0o777
    if mode not in {0o400, 0o600}:
        raise WorkerAgentError("model profile permissions must be 0400 or 0600")
    try:
        value = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkerAgentError("unable to load model profile") from exc
    if not isinstance(value, dict):
        raise WorkerAgentError("model profile must be a JSON object")
    endpoint = value.get("endpoint")
    api_key = value.get("api_key")
    allowed_models = value.get("allowed_models")
    default_model = value.get("default_model")
    api_style = value.get("api_style", "openai_chat")
    provider_pin = value.get("provider_pin")
    if not isinstance(endpoint, str) or not endpoint.startswith(("http://", "https://")):
        raise WorkerAgentError("model profile endpoint must use http(s)")
    if not isinstance(api_key, str) or not api_key:
        raise WorkerAgentError("model profile api_key is missing")
    if (
        not isinstance(allowed_models, list)
        or not allowed_models
        or any(not isinstance(item, str) or not item for item in allowed_models)
    ):
        raise WorkerAgentError("model profile allowed_models must be a non-empty string list")
    if default_model is not None and default_model not in allowed_models:
        raise WorkerAgentError("model profile default_model is not allowed")
    if api_style not in {"openai_chat", "anthropic_messages"}:
        raise WorkerAgentError("model profile api_style is unsupported")

    normalized_provider_pin = None
    if provider_pin is not None:
        if not isinstance(provider_pin, dict):
            raise WorkerAgentError("model profile provider_pin must be an object")
        unknown = set(provider_pin) - {
            "only", "order", "allow_fallbacks", "require_parameters"
        }
        if unknown:
            raise WorkerAgentError(
                "model profile provider_pin contains unsupported keys: "
                + ", ".join(sorted(unknown))
            )
        only = provider_pin.get("only")
        order = provider_pin.get("order")
        if (
            not isinstance(only, list)
            or len(only) != 1
            or any(
                not isinstance(item, str)
                or not item
                or len(item) > 128
                or "\x00" in item
                for item in only
            )
        ):
            raise WorkerAgentError(
                "model profile provider_pin.only must contain exactly one provider"
            )
        if order != only:
            raise WorkerAgentError(
                "model profile provider_pin.order must equal provider_pin.only"
            )
        if provider_pin.get("allow_fallbacks") is not False:
            raise WorkerAgentError(
                "model profile provider_pin requires allow_fallbacks=false"
            )
        if provider_pin.get("require_parameters") is not True:
            raise WorkerAgentError(
                "model profile provider_pin requires require_parameters=true"
            )
        normalized_provider_pin = {
            "only": list(only),
            "order": list(order),
            "allow_fallbacks": False,
            "require_parameters": True,
        }

    return {
        "endpoint": endpoint,
        "api_key": api_key,
        "allowed_models": list(dict.fromkeys(allowed_models)),
        "default_model": default_model,
        "api_style": api_style,
        "provider_pin": normalized_provider_pin,
    }


def _validate_model_messages(messages: object) -> list[dict[str, str]]:
    if not isinstance(messages, list) or not messages or len(messages) > 128:
        raise WorkerAgentError("model_http messages must contain 1..128 entries")
    clean_messages: list[dict[str, str]] = []
    total_chars = 0
    for item in messages:
        if not isinstance(item, dict):
            raise WorkerAgentError("model_http message must be an object")
        role = item.get("role")
        item_content = item.get("content")
        if role not in {"system", "user", "assistant"}:
            raise WorkerAgentError("model_http message role is invalid")
        if not isinstance(item_content, str):
            raise WorkerAgentError("model_http message content must be a string")
        total_chars += len(item_content)
        if total_chars > 1000000:
            raise WorkerAgentError("model_http messages exceed 1000000 characters")
        clean_messages.append({"role": role, "content": item_content})
    return clean_messages


def _validate_model_parameters(parameters: object, profile: dict) -> dict:
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict):
        raise WorkerAgentError("model_http parameters must be an object")
    if profile["api_style"] == "anthropic_messages":
        allowed_parameter_keys = {
            "temperature",
            "top_p",
            "top_k",
            "max_tokens",
            "stop_sequences",
        }
        if "max_tokens" not in parameters:
            raise WorkerAgentError(
                "anthropic_messages model_http requests require max_tokens"
            )
    else:
        allowed_parameter_keys = {
            "temperature",
            "top_p",
            "max_tokens",
            "seed",
            "stop",
        }
    unknown = set(parameters) - allowed_parameter_keys
    if unknown:
        raise WorkerAgentError(
            "unsupported model_http parameters: " + ", ".join(sorted(unknown))
        )
    return dict(parameters)


def _load_model_request(workspace: Path, spec: dict, profile: dict) -> dict:
    path = workspace / spec["entrypoint"]
    if not path.is_file() or path.is_symlink():
        raise WorkerAgentError("model_http entrypoint must be a tracked JSON file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkerAgentError("model_http request file is invalid JSON") from exc
    if not isinstance(value, dict):
        raise WorkerAgentError("model_http request file must be a JSON object")

    schema_version = value.get("schema_version")
    if schema_version not in {1, 2}:
        raise WorkerAgentError("model_http request schema_version must be 1 or 2")

    model = value.get("model") or profile.get("default_model")
    if not isinstance(model, str) or model not in profile["allowed_models"]:
        raise WorkerAgentError("requested model is not allowed by model profile")

    if schema_version == 1:
        return {
            "schema_version": 1,
            "model": model,
            "cases": [
                {
                    "case_id": "single",
                    "messages": _validate_model_messages(value.get("messages")),
                    "parameters": _validate_model_parameters(
                        value.get("parameters") or {}, profile
                    ),
                }
            ],
            "continue_on_error": False,
        }

    cases = value.get("cases")
    if not isinstance(cases, list) or not cases or len(cases) > 20:
        raise WorkerAgentError("model_http batch cases must contain 1..20 entries")
    default_parameters = _validate_model_parameters(
        value.get("parameters") or {}, profile
    )
    seen_case_ids: set[str] = set()
    clean_cases: list[dict] = []
    aggregate_chars = 0
    for item in cases:
        if not isinstance(item, dict):
            raise WorkerAgentError("model_http batch case must be an object")
        case_id = item.get("case_id")
        if (
            not isinstance(case_id, str)
            or not _EXEC_ID_RE.fullmatch(case_id)
            or case_id in seen_case_ids
        ):
            raise WorkerAgentError(
                "model_http batch case_id must be unique and canonical"
            )
        seen_case_ids.add(case_id)
        messages = _validate_model_messages(item.get("messages"))
        aggregate_chars += sum(len(message["content"]) for message in messages)
        if aggregate_chars > 2000000:
            raise WorkerAgentError(
                "model_http batch messages exceed 2000000 aggregate characters"
            )
        parameters = dict(default_parameters)
        case_parameters = item.get("parameters") or {}
        if not isinstance(case_parameters, dict):
            raise WorkerAgentError(
                "model_http batch case parameters must be an object"
            )
        parameters.update(case_parameters)
        parameters = _validate_model_parameters(parameters, profile)
        clean_cases.append(
            {
                "case_id": case_id,
                "messages": messages,
                "parameters": parameters,
            }
        )
    continue_on_error = value.get("continue_on_error", True)
    if not isinstance(continue_on_error, bool):
        raise WorkerAgentError("model_http continue_on_error must be boolean")
    return {
        "schema_version": 2,
        "model": model,
        "cases": clean_cases,
        "continue_on_error": continue_on_error,
    }


def _model_http_body(
    *,
    profile: dict,
    model: str,
    messages: list[dict[str, str]],
    parameters: dict,
) -> dict:
    body = {
        "model": model,
        "messages": messages,
        **parameters,
    }
    if profile["api_style"] == "openai_chat":
        body["stream"] = False
    if profile.get("provider_pin") is not None:
        body["provider"] = profile["provider_pin"]
    return body


def _parse_model_http_response(profile: dict, raw: bytes) -> tuple[object, str | None]:
    parsed = None
    assistant_text = None
    if raw:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, None
    if isinstance(parsed, dict):
        if profile["api_style"] == "anthropic_messages":
            response_content = parsed.get("content")
            if isinstance(response_content, list):
                assistant_text = "".join(
                    str(part.get("text") or "")
                    for part in response_content
                    if isinstance(part, dict) and part.get("type") == "text"
                )
        else:
            try:
                assistant_text = parsed["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                assistant_text = None
    return parsed, assistant_text if isinstance(assistant_text, str) else None


def _model_http_reported_cost(parsed: object) -> float | None:
    if not isinstance(parsed, dict):
        return None
    usage = parsed.get("usage")
    if not isinstance(usage, dict):
        return None
    cost = usage.get("cost")
    if isinstance(cost, (int, float)):
        return float(cost)
    return None


def _execute_model_http_case(
    *,
    profile: dict,
    model: str,
    case: dict,
    timeout_seconds: float,
) -> tuple[dict, bytes, bytes, dict[str, str], bool]:
    body = _model_http_body(
        profile=profile,
        model=model,
        messages=case["messages"],
        parameters=case["parameters"],
    )
    canonical_request = json.dumps(
        body,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    req = urllib.request.Request(
        profile["endpoint"],
        data=canonical_request,
        headers={
            "Authorization": f"Bearer {profile['api_key']}",
            "Content-Type": "application/json",
            "User-Agent": "execution-fabric-model-http/0.3",
        },
        method="POST",
    )

    started = time.monotonic()
    http_status = None
    response_headers: dict[str, str] = {}
    raw = b""
    error_text = None
    timed_out = False
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            http_status = int(resp.status)
            response_headers = {
                str(key): str(value)
                for key, value in resp.headers.items()
                if str(key).lower()
                not in {"authorization", "proxy-authorization", "set-cookie"}
            }
            raw = resp.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise WorkerAgentError("model_http response exceeds 4 MiB")
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        if exc.headers is not None:
            response_headers = {
                str(key): str(value)
                for key, value in exc.headers.items()
                if str(key).lower()
                not in {"authorization", "proxy-authorization", "set-cookie"}
            }
        raw = exc.read(65536)
        error_text = f"model endpoint returned HTTP {http_status}"
    except (TimeoutError, OSError) as exc:
        timed_out = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
        error_text = (
            "model endpoint timed out"
            if timed_out
            else "model endpoint request failed"
        )

    latency_ms = int((time.monotonic() - started) * 1000)
    parsed, assistant_text = _parse_model_http_response(profile, raw)
    if raw and parsed is None and error_text is None:
        error_text = "model endpoint returned non-JSON response"
    if parsed is not None and assistant_text is None and error_text is None:
        error_text = "model endpoint response has no assistant message"

    success = (
        error_text is None
        and http_status is not None
        and 200 <= http_status < 300
        and isinstance(assistant_text, str)
    )
    result = {
        "case_id": case["case_id"],
        "status": "ok" if success else "error",
        "request_sha256": hashlib.sha256(canonical_request).hexdigest(),
        "response_sha256": hashlib.sha256(raw).hexdigest(),
        "http_status": http_status,
        "latency_ms": latency_ms,
        "assistant_text": assistant_text,
        "response": parsed,
        "response_headers": response_headers,
        "reported_cost": _model_http_reported_cost(parsed),
        "timed_out": timed_out,
        "error": error_text,
    }
    return result, canonical_request, raw, response_headers, timed_out


def _execute_model_http(
    *,
    args: argparse.Namespace,
    spec: dict,
    workspace: Path,
    repository: str,
    commit: str,
) -> dict:
    profile_name = spec["model_profile"]
    profile = _load_model_profile(args, profile_name)
    request_value = _load_model_request(workspace, spec, profile)

    output = workspace / "output"
    output.mkdir(parents=True, exist_ok=True)
    cases_dir = output / "model-http-cases"
    if request_value["schema_version"] == 2:
        cases_dir.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + float(spec["timeout_seconds"])
    case_results: list[dict] = []
    any_case_timed_out = False

    for index, case in enumerate(request_value["cases"], start=1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result = {
                "case_id": case["case_id"],
                "status": "error",
                "request_sha256": None,
                "response_sha256": None,
                "http_status": None,
                "latency_ms": None,
                "assistant_text": None,
                "response": None,
                "response_headers": {},
                "reported_cost": None,
                "timed_out": True,
                "error": "model_http batch execution deadline exhausted",
            }
            case_results.append(result)
            any_case_timed_out = True
            if not request_value["continue_on_error"]:
                break
            continue

        result, canonical_request, raw, response_headers, timed_out = (
            _execute_model_http_case(
                profile=profile,
                model=request_value["model"],
                case=case,
                timeout_seconds=max(1.0, remaining),
            )
        )
        case_results.append(result)
        any_case_timed_out = any_case_timed_out or timed_out

        if request_value["schema_version"] == 1:
            (output / "model-http-request.body").write_bytes(canonical_request)
            (output / "model-http-response.body").write_bytes(raw)
            (output / "model-http-response.headers.json").write_text(
                json.dumps(response_headers, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        else:
            case_dir = cases_dir / case["case_id"]
            case_dir.mkdir(parents=True, exist_ok=True)
            (case_dir / "request.body").write_bytes(canonical_request)
            (case_dir / "response.body").write_bytes(raw)
            (case_dir / "response.headers.json").write_text(
                json.dumps(response_headers, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        if result["status"] != "ok" and not request_value["continue_on_error"]:
            break

    success_count = sum(item["status"] == "ok" for item in case_results)
    error_count = len(case_results) - success_count
    costs = [
        float(item["reported_cost"])
        for item in case_results
        if isinstance(item.get("reported_cost"), (int, float))
    ]
    reported_total_cost = sum(costs) if costs else None

    if request_value["schema_version"] == 1:
        single = case_results[0]
        result = {
            "protocol_version": "0.3",
            "model_profile": profile_name,
            "api_style": profile["api_style"],
            "model": request_value["model"],
            "provider_pin": profile.get("provider_pin"),
            **{key: value for key, value in single.items() if key != "case_id"},
        }
    else:
        result = {
            "protocol_version": "0.3",
            "batch": True,
            "model_profile": profile_name,
            "api_style": profile["api_style"],
            "model": request_value["model"],
            "provider_pin": profile.get("provider_pin"),
            "case_count": len(case_results),
            "planned_case_count": len(request_value["cases"]),
            "success_count": success_count,
            "error_count": error_count,
            "timed_out_count": sum(bool(item["timed_out"]) for item in case_results),
            "reported_total_cost": reported_total_cost,
            "cases": case_results,
        }

    (output / "model-http-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    all_success = (
        len(case_results) == len(request_value["cases"])
        and error_count == 0
    )
    if request_value["schema_version"] == 1:
        receipt_timed_out = bool(case_results[0]["timed_out"])
        receipt_status = (
            "timed_out"
            if receipt_timed_out
            else ("succeeded" if all_success else "failed")
        )
    else:
        receipt_timed_out = False
        receipt_status = "succeeded" if all_success else "failed"

    cap = spec["max_output_chars"]
    stdout = (
        f"MODEL HTTP: {'PASS' if all_success else 'FAIL'}\n"
        f"profile={profile_name}\n"
        f"api_style={profile['api_style']}\n"
        f"model={request_value['model']}\n"
        f"schema_version={request_value['schema_version']}\n"
        f"cases={len(case_results)}/{len(request_value['cases'])}\n"
        f"successes={success_count}\n"
        f"errors={error_count}\n"
        f"reported_total_cost={reported_total_cost}\n"
    )
    stderr = "" if all_success else "one or more model_http cases failed"
    receipt = {
        "protocol_version": "0.1",
        "execution_id": spec["execution_id"],
        "status": receipt_status,
        "source_repository": repository,
        "source_commit": commit.lower(),
        "runner_profile": "model_http",
        "network_mode": spec["network_mode"],
        "returncode": 0 if all_success else 1,
        "timed_out": receipt_timed_out,
        "stdout": stdout[-cap:],
        "stderr": stderr[-cap:],
        "output_truncated": len(stdout) > cap or len(stderr) > cap,
        "artifacts": _collect_artifacts(workspace, spec),
        "environment": {
            "worker_python": sys.version.split()[0],
            "platform": platform.platform(),
            "sandbox": "server-owned-model-http",
            "dependency_install": False,
            "model_profile": profile_name,
            "api_style": profile["api_style"],
            "model": request_value["model"],
            "provider_pin": profile.get("provider_pin"),
            "model_http_schema_version": request_value["schema_version"],
            "case_count": len(case_results),
        },
        "evidence_sha256": None,
        "error": None,
    }
    receipt["evidence_sha256"] = _interactive_receipt_hash(receipt)
    return receipt


def _collect_artifacts(workspace: Path, spec: dict) -> list[dict]:
    records: list[dict] = []
    seen: set[Path] = set()
    total = 0

    for pattern in spec["artifacts"]:
        for path in sorted(workspace.glob(pattern)):
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(workspace.resolve())
            except (OSError, ValueError):
                continue
            if resolved in seen or not resolved.is_file() or resolved.is_symlink():
                continue
            relative = resolved.relative_to(workspace.resolve())
            if ".git" in relative.parts or ".ef-venv" in relative.parts:
                continue
            size = resolved.stat().st_size
            if size > spec["max_artifact_bytes"]:
                continue
            if total + size > spec["max_total_artifact_bytes"]:
                continue
            if len(records) >= spec["max_artifacts"]:
                return records
            data = resolved.read_bytes()
            records.append(
                {
                    "path": relative.as_posix(),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                    "encoding": "base64",
                    "content_base64": base64.b64encode(data).decode("ascii"),
                }
            )
            seen.add(resolved)
            total += len(data)
    return records


def _interactive_receipt_hash(value: dict) -> str:
    payload = dict(value)
    payload["evidence_sha256"] = None
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _execute_interactive(
    *,
    args: argparse.Namespace,
    lease: dict,
    repository: str,
    revision: str,
    destination: Path,
    commit: str,
) -> dict:
    if not getattr(args, "allow_interactive_exec", False):
        raise WorkerAgentError(
            "interactive_execute is disabled on this worker; "
            "restart with --allow-interactive-exec"
        )
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise WorkerAgentError("bubblewrap (bwrap) is required for interactive execution")

    spec = _validate_interactive_spec(lease, repository, revision)
    if commit.lower() != spec["source_commit"].lower():
        raise WorkerAgentError("materialized commit does not match interactive source_commit")

    network_enabled = spec["network_mode"] == "system_default"
    if network_enabled and not getattr(args, "allow_interactive_network", False):
        raise WorkerAgentError(
            "interactive system_default network requires --allow-interactive-network"
        )

    with tempfile.TemporaryDirectory(
        prefix=f"ef-interactive-{spec['execution_id']}-",
        dir=str(getattr(args, "exec_spool_root", None) or tempfile.gettempdir()),
    ) as temp_dir:
        workspace = Path(temp_dir) / "workspace"
        _export_tracked_snapshot(destination, workspace)

        cwd_path = workspace if spec["cwd"] == "." else workspace / spec["cwd"]
        if not cwd_path.is_dir():
            raise WorkerAgentError("interactive cwd is missing from source snapshot")

        entrypoint = (
            workspace
            if spec["entrypoint"] == "."
            else workspace / spec["entrypoint"]
        )
        if spec["runner_profile"] == "python" and not entrypoint.is_file():
            raise WorkerAgentError("interactive Python entrypoint is missing")
        if (
            spec["runner_profile"] == "pytest"
            and spec["entrypoint"] != "."
            and not entrypoint.exists()
        ):
            raise WorkerAgentError("interactive pytest entrypoint is missing")
        if spec["runner_profile"] == "repository_script":
            if not entrypoint.is_file():
                raise WorkerAgentError(
                    "interactive repository_script entrypoint is missing"
                )
            if not (entrypoint.stat().st_mode & 0o111):
                raise WorkerAgentError(
                    "interactive repository_script entrypoint is not executable"
                )
        if spec["runner_profile"] == "model_http":
            if not entrypoint.is_file():
                raise WorkerAgentError(
                    "interactive model_http entrypoint is missing"
                )
            return _execute_model_http(
                args=args,
                spec=spec,
                workspace=workspace,
                repository=repository,
                commit=commit,
            )

        if spec["runner_profile"] in {"python", "pytest"}:
            python = _prepare_python_runtime(
                spec=spec,
                workspace=workspace,
                bwrap=bwrap,
                network_enabled=network_enabled,
                allow_python_deps=getattr(args, "allow_python_deps", False),
            )
        else:
            python = None

        if spec["runner_profile"] == "python":
            argv = [
                python,
                f"/workspace/{spec['entrypoint']}",
                *spec["args"],
            ]
        elif spec["runner_profile"] == "pytest":
            target = (
                "."
                if spec["entrypoint"] == "."
                else f"/workspace/{spec['entrypoint']}"
            )
            argv = [python, "-m", "pytest", target, *spec["args"]]
        else:
            argv = [
                f"/workspace/{spec['entrypoint']}",
                *spec["args"],
            ]

        model_proxy_profile = spec.get("model_profile")
        if model_proxy_profile is not None:
            profile = _load_model_profile(args, model_proxy_profile)
            with LeaseModelProxy(
                profile,
                timeout_seconds=spec["timeout_seconds"],
            ) as model_proxy:
                runtime_environment = dict(spec["environment"])
                runtime_environment.update(
                    {
                        "EF_MODEL_PROXY_BASE_URL": model_proxy.base_url,
                        "EF_MODEL_PROXY_API_KEY": model_proxy.api_key,
                        "EF_MODEL_PROXY_PROFILE": model_proxy_profile,
                    }
                )
                returncode, timed_out, stdout, stderr = _run_sandbox(
                    bwrap=bwrap,
                    workspace=workspace,
                    cwd=spec["cwd"],
                    argv=argv,
                    environment=runtime_environment,
                    network_enabled=network_enabled,
                    timeout_seconds=spec["timeout_seconds"],
                )
                stdout = model_proxy.redact(stdout)
                stderr = model_proxy.redact(stderr)
        else:
            returncode, timed_out, stdout, stderr = _run_sandbox(
                bwrap=bwrap,
                workspace=workspace,
                cwd=spec["cwd"],
                argv=argv,
                environment=spec["environment"],
                network_enabled=network_enabled,
                timeout_seconds=spec["timeout_seconds"],
            )

        cap = spec["max_output_chars"]
        status = (
            "timed_out"
            if timed_out
            else ("succeeded" if returncode == 0 else "failed")
        )
        receipt = {
            "protocol_version": "0.1",
            "execution_id": spec["execution_id"],
            "status": status,
            "source_repository": repository,
            "source_commit": commit.lower(),
            "runner_profile": spec["runner_profile"],
            "network_mode": spec["network_mode"],
            "returncode": returncode,
            "timed_out": timed_out,
            "stdout": stdout[-cap:],
            "stderr": stderr[-cap:],
            "output_truncated": len(stdout) > cap or len(stderr) > cap,
            "artifacts": _collect_artifacts(workspace, spec),
            "environment": {
                "worker_python": sys.version.split()[0],
                "platform": platform.platform(),
                "sandbox": "bubblewrap",
                "dependency_install": spec["requirements_path"] is not None,
                "model_proxy": model_proxy_profile is not None,
                "model_profile": model_proxy_profile,
            },
            "evidence_sha256": None,
            "error": None,
        }
        receipt["evidence_sha256"] = _interactive_receipt_hash(receipt)
        return receipt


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
    handler = "unknown"
    renewer = _LeaseRenewer(
        broker=args.broker,
        context=context,
        worker_token=worker_token,
        lease=lease,
        lease_seconds=args.lease_seconds,
    )
    renewer.start()
    try:
        handler = _handler_from_lease(lease)
        if handler not in {"source_materialize", "interactive_execute"}:
            raise WorkerAgentError(f"unsupported worker handler: {handler}")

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

        if handler == "source_materialize":
            receipt = {
                "status": "succeeded",
                "operation": "git_materialize",
                "repository": repository,
                "revision": revision,
                "commit": commit,
                "path": str(destination),
            }
        else:
            interactive = _execute_interactive(
                args=args,
                lease=lease,
                repository=repository,
                revision=revision,
                destination=destination,
                commit=commit,
            )
            receipt = {
                "status": interactive["status"],
                "operation": "interactive_execute",
                "repository": repository,
                "revision": revision,
                "commit": commit,
                "interactive_execution": interactive,
            }

        renewer.stop()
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
        print(f"operation={receipt['operation']}")
        print(f"repository={repository}")
        print(f"revision={revision}")
        print(f"commit={commit}")
        if handler == "source_materialize":
            print(f"destination={destination}")
        else:
            print(f"execution_id={receipt['interactive_execution']['execution_id']}")
            print(f"execution_status={receipt['interactive_execution']['status']}")
            print(
                "evidence_sha256="
                f"{receipt['interactive_execution']['evidence_sha256']}"
            )
        return True
    except Exception as exc:
        renewer.stop()
        try:
            fail(
                broker=args.broker,
                context=context,
                worker_token=worker_token,
                lease=lease,
                failure={
                    "stage": handler,
                    "error": str(exc)[-1000:],
                },
                requeue=args.requeue_on_failure,
            )
        except Exception:
            pass
        raise
    finally:
        renewer.stop()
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
        description=(
            "Poll EF Core, claim Git source tasks, materialize them safely, "
            "and optionally execute bounded interactive experiments."
        )
    )
    parser.add_argument("--broker", required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--worker-token-file", required=True, type=Path)
    parser.add_argument("--dest-root", type=Path, default=Path.home() / "ef-sources")
    parser.add_argument("--lease-seconds", type=int, default=900)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--idle-sleep", type=float, default=10.0)
    parser.add_argument("--requeue-on-failure", action="store_true")
    parser.add_argument(
        "--allow-interactive-exec",
        action="store_true",
        help="allow interactive_execute leases on this worker",
    )
    parser.add_argument(
        "--allow-interactive-network",
        action="store_true",
        help="allow interactive specs with network_mode=system_default",
    )
    parser.add_argument(
        "--allow-python-deps",
        action="store_true",
        help="allow requirements_path installation inside the sandbox",
    )
    parser.add_argument(
        "--exec-spool-root",
        type=Path,
        help="parent for ephemeral interactive execution workspaces",
    )
    parser.add_argument(
        "--model-profile-dir",
        type=Path,
        help="server-owned directory containing <profile>.json model credentials",
    )
    parser.add_argument(
        "--allow-model-profile",
        action="append",
        default=[],
        help="allow one named server-owned model profile; repeatable",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.lease_seconds <= 0 or args.lease_seconds > 86400:
        raise SystemExit("--lease-seconds must be in 1..86400")
    if args.exec_spool_root is not None:
        args.exec_spool_root = args.exec_spool_root.expanduser()
        args.exec_spool_root.mkdir(parents=True, exist_ok=True)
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
