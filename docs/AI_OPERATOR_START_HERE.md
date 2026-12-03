# AI / Operator start here

This repository is the **public, secret-free bootstrap and ordinary-worker
entrypoint** for Execution Fabric managed Git.

Use this document when an AI agent or human operator is taking over without the
original chat history.

## First decide the host role

### Fresh trusted EF Core

Use this public repository only to acquire/refresh the private
`tcjj3/ExecutionFabric` checkout.

Then switch to the private repository and read, in order:

```text
docs/AI_OPERATOR_START_HERE.md
docs/PRODUCTION_GIT_AUTHORITY_PROFILE.yaml
```

Those private documents are the authority for current production App IDs,
Installation IDs, Core paths, broker service configuration and repository
scopes.

Do not invent those values from examples in this public repository.

### Ordinary EF worker

Read:

```text
docs/NEW_WORKER_RUNBOOK.md
docs/SYSTEMD_WORKER_INSTALL.md
```

The worker receives only:

```text
EF enrollment token
broker CA/public certificate
public bootstrap code
local source
```

It must not receive GitHub App private keys, PATs, GitHub SSH private keys,
deploy keys or long-lived installation tokens.

### Worker participating in Interactive Execution

Read:

~~~text
docs/INTERACTIVE_EXECUTION_WORKER.md
~~~

Interactive execution is disabled by default. Enabling it does not grant raw shell or GitHub write authority. The worker still receives only its EF enrollment token, broker CA and public bootstrap code.

The private ExecutionFabric production profile is authoritative for whether a particular resource is actually enabled for interactive execution.

### Worker performing an approved controlled write

Read:

```text
docs/CONTROLLED_GITHUB_PUSH.md
```

The worker uses `worker_git_push.py` with an already-created Core-side
`grant_id`.

The worker does **not** receive the GitHub Write App token and cannot choose the
repository, source commit, target ref, force/delete semantics or GitHub
permission level.

## Fresh trusted Core bootstrap

Acquire this public repository:

```bash
git clone https://github.com/tcjj3/execution-fabric-bootstrap.git
cd execution-fabric-bootstrap
```

Install the **Read App** private key only on the trusted Core, then use:

```bash
python3 bootstrap.py \
  --issuer YOUR_READ_APP_ID_OR_CLIENT_ID \
  --installation-id YOUR_READ_INSTALLATION_ID \
  --key ~/.config/execution-fabric/secrets/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --ref main \
  --dest ~/ExecutionFabric-prod
```

After that, stop using this public repository as the authority for Core
production policy. Enter the private checkout and follow its
`docs/AI_OPERATOR_START_HERE.md`.

## trusted-owner trusted-Core rollout

When deploying or repairing current tcjj3 Interactive Execution authority, use
the bootstrap-safe trusted-owner wrapper rather than assuming the private
checkout already exists:

```bash
cd /home/debian/execution-fabric-bootstrap
git pull --ff-only

sudo bash deploy/rollout_trusted_owner_core_from_bootstrap.sh \
  --owner tcjj3 \
  --model-profile openrouter-gpt56-sol
```

The wrapper is safe for first bootstrap and later refresh. It must run on the
trusted Core host, not on an ordinary worker or Open Terminal container.

## Upgrade an existing worker to trusted-owner profile authority

On the OpenWebUI/EF worker host:

~~~bash
cd /home/debian/ai-workspaces/.execution-fabric-bootstrap
git pull --ff-only
sudo bash deploy/rollout_trusted_owner_worker.sh
~~~

This does not ask for, rewrite, or expose model API keys. It widens only the
worker's standing authority to use valid protected profiles already present (or
later added) in the profile directory.

## Refresh an existing private Core checkout

Do not use a plain unauthenticated `git pull` against the credential-free
private GitHub origin.

Use:

```bash
python3 refresh_checkout.py \
  --issuer YOUR_READ_APP_ID_OR_CLIENT_ID \
  --installation-id YOUR_READ_INSTALLATION_ID \
  --key ~/.config/execution-fabric/secrets/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --checkout ~/ExecutionFabric-prod \
  --ref main
```

The helper uses transient `GIT_ASKPASS`, fast-forwards only, leaves the remote
credential-free and revokes the read credential afterwards.

## Security invariant for Git remotes

Persisted remotes must remain:

```text
https://github.com/<owner>/<repo>.git
```

Never persist:

```text
PAT in URL
installation token in URL
x-access-token credential in URL
SSH private key dependency on ordinary workers
```

## Controlled write boundary

The public presence of `worker_git_push.py` does not itself grant write
authority.

A write requires all Core-side controls, including:

```text
human-approved one-shot grant
exact repository
exact source commit
exact refs/heads target
exact worker/resource
unexpired grant
live lease/fencing authority
Write App installation coverage
Core broker owner/repository write policy
```

The raw GitHub Write App token remains on the trusted Core.

## Trusted-owner execution

The public bootstrap supports a persistent worker profile mode and a
bootstrap-safe Core trusted-owner rollout. Current deployment truth still lives
in the private production profile.

When that profile says trusted-owner mode is deployed:

- a new `tcjj3/*` source repository does not need another Core mailbox
  allowlist edit;
- an already enrolled worker does not need another Core resource allowlist edit;
- a valid protected local model profile does not need another worker service
  reinstall or Core model-profile allowlist edit.

GitHub App installation coverage, worker enrollment, exact source/resource
binding, secret isolation and one-shot controlled-write grants remain real
boundaries.

## When examples conflict

This public repository intentionally contains generic examples for different
worker layouts.

For **current tcjj3 production values**, the private
`ExecutionFabric/docs/PRODUCTION_GIT_AUTHORITY_PROFILE.yaml` is authoritative.

For CLI syntax, current source / `--help` is authoritative.

Never resolve a mismatch by copying a private key to a worker, adding a PAT, or
disabling TLS verification.
