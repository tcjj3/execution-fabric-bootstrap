# Controlled GitHub push client

`worker_git_push.py` is the ordinary-worker entrypoint for a single
human-approved GitHub write.

The worker still never receives a GitHub write credential. It uploads a Git
bundle to the trusted EF Core, which performs the exact GitHub push with the
separate Write App.


For current production Core/App IDs, repository scopes and host paths, do not
infer values from worker examples. Use the private
`ExecutionFabric/docs/PRODUCTION_GIT_AUTHORITY_PROFILE.yaml`.

## Preconditions

The trusted Core must already have:

- the existing Read App configured;
- the separate Write App configured;
- a pending `ef-git-write-grant` for this exact worker/repository/commit/ref.

The worker needs only:

- EF worker enrollment token;
- broker CA/public certificate;
- this public bootstrap repository;
- the local Git checkout containing the approved commit;
- the grant ID shown by the human approval CLI.

## Worker deployment preflight

Before the human creates the short-lived grant, make sure the worker is running
the current public bootstrap client:

```bash
cd /path/to/execution-fabric-bootstrap
git pull --ff-only
test -f worker_git_push.py
python3 -m py_compile worker_git_push.py
```

Do this before the grant TTL starts. A missing/stale client should be fixed
first rather than consuming a human approval window.

If the repository is shared between a containerized Open Terminal and the host,
remember that Git linked worktrees store absolute gitdir paths. A worktree that
will be passed to the **host** EF worker must be created from the host namespace.

## Human approval on the Core

Example:

```bash
ef-git-write-grant \
  --registry ~/.local/state/execution-fabric/managed.sqlite3 \
  --repo tcjj3/ExecutionFabric \
  --commit EXACT_COMMIT_SHA \
  --target refs/heads/fix/strict-lease-expiry \
  --resource openwebui-vps-6037c57b \
  --ttl 300
```

The command prints a `grant_id`. It never prints a GitHub credential.

## Worker push

```bash
python3 worker_git_push.py \
  --broker https://EF_CORE:9443 \
  --ca-file ~/.config/execution-fabric/broker/broker.crt \
  --worker-token-file ~/.config/execution-fabric/broker/worker-token \
  --grant-id gwg_... \
  --repo-path /path/to/local/repository
```

The client does **not** accept:

```text
--repo
--commit
--target
--force
--force-with-lease
--delete
raw refspecs
```

Repository, source commit and target ref come only from the frozen Core-side
grant.

## Local checks

Before uploading anything, the client verifies:

- the path is a Git checkout;
- `origin` is exactly the approved clean GitHub HTTPS URL;
- the approved exact commit exists locally;
- the grant is one-shot;
- force and delete semantics are false.

It creates a temporary single-head bundle at exactly
`refs/ef-write/<grant_id>`. Non-canonical grant IDs are rejected rather than
rewritten, so the uploaded bundle is cryptographically tied to the same
one-shot approval metadata the Core will consume.

## What crosses the network

Worker -> Core:

```text
EF worker token (Bearer over TLS)
grant/run/lease/fencing metadata
approved Git bundle
```

Core -> Worker:

```text
frozen grant metadata
final push result
```

A GitHub `contents:write` token never crosses to the worker.

## Approval window and operation lease

The human grant normally expires after 300 seconds. The dedicated write
operation lease defaults to 900 seconds and is only a fencing lifetime for a
push that starts while the grant is still valid.

The longer lease does not extend approval: after `grant_expires_at`, the Core
will refuse to consume an unused grant even if the worker still holds the write
run lease.

## Failure behavior

A repo/commit/ref mismatch is rejected before grant consumption.

Once the Core consumes the grant, any token issuance, bundle verification or
push failure burns that grant. A new human approval is required.

A non-fast-forward push fails. The Core does not retry with force.


An expected-negative replay with an already consumed grant should return
`403 / forbidden`. When testing this interactively over SSH, avoid leaving
`set -euo pipefail` enabled in the parent shell; the expected non-zero client
exit can terminate the SSH shell and look like a transport failure.

## Security rationale

A raw GitHub write installation token is repository-scoped but not branch/ref
scoped. Keeping it on the Core is what makes the approved exact target ref an
enforceable security boundary even when the worker is assumed compromised.

See the private ExecutionFabric repository:

```text
docs/CONTROLLED_GITHUB_WRITE.md
docs/GITHUB_WRITE_APP_SETUP_RUNBOOK.md
```
