# execution-fabric-bootstrap

Zero-dependency bootstrap for securely acquiring a private
[Execution Fabric](https://github.com/tcjj3/ExecutionFabric) checkout with a
GitHub App.

This repository is intentionally **public and secret-free**. Its purpose is to
solve the bootstrap boundary:

> **AI / operator handoff:** if operating without chat history, start with
> [docs/AI_OPERATOR_START_HERE.md](docs/AI_OPERATOR_START_HERE.md). For current
> trusted-Core production IDs/paths/repository scopes, that document directs
> the operator to the private ExecutionFabric production profile.

```text
fresh trusted EF Core
        |
        | public bootstrap code
        v
GitHub App private key (local only)
        |
        v
repo-scoped installation token
        |
        v
private ExecutionFabric repository
```

`execution-fabric-bootstrap` is **not** the Execution Fabric runtime and is not
a general worker credential broker.

## Security model

The bootstrap host is a trusted EF Core / credential-broker candidate.

The GitHub App private key:

- stays on that trusted host;
- must never be committed to this repository;
- must never be copied to ordinary EF workers;
- is used only to sign a short-lived App JWT.

The installation token requested by `bootstrap.py` is narrowed to:

```text
one repository
contents: read
```

The token is passed to Git through a temporary `GIT_ASKPASS` helper, is never
embedded in the Git remote URL, and is revoked after the clone attempt. GitHub
installation tokens also expire automatically.

See `SECURITY.md` for the complete boundary.

## Requirements

A fresh Linux host only needs:

```text
python3
openssl
git
ca-certificates
```

For Debian/Ubuntu:

```bash
apt-get update
apt-get install -y python3 openssl git ca-certificates
```

No Python packages are required.

## Bootstrap a fresh trusted EF Core

### 1. Acquire this public bootstrap repository

No private GitHub credential is required:

```bash
git clone https://github.com/tcjj3/execution-fabric-bootstrap.git
cd execution-fabric-bootstrap
```

Alternatively, fetch only `bootstrap.py` from the public repository.

### 2. Transfer the GitHub App private key

From a trusted administration machine, copy the `.pem` file to the new EF Core
using your existing secure host-access path, for example SCP.

On the EF Core:

```bash
install -d -m 700 ~/.config/execution-fabric/secrets
install -m 600 /path/to/downloaded-app-key.pem \
  ~/.config/execution-fabric/secrets/github-app.pem
```

The bootstrap fails closed if this private key is group- or world-readable.

### 3. Run the bootstrap

GitHub recommends the App **Client ID** as the JWT issuer; the App ID is also
accepted.

```bash
python3 bootstrap.py \
  --issuer YOUR_GITHUB_APP_CLIENT_ID_OR_APP_ID \
  --installation-id YOUR_INSTALLATION_ID \
  --key ~/.config/execution-fabric/secrets/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --dest ~/ExecutionFabric
```

Success looks like:

```text
Execution Fabric bootstrap: PASS
repository=tcjj3/ExecutionFabric
permissions=contents:read
token_expires_at=...
destination=/.../ExecutionFabric
```

The token itself is never printed.

### 4. Verify the resulting checkout

```bash
cd ~/ExecutionFabric
git remote -v
git status
```

The remote must remain a clean HTTPS URL:

```text
https://github.com/tcjj3/ExecutionFabric.git
```

No installation token should appear in `.git/config`.



## Bootstrap-safe trusted-owner Core rollout

For current tcjj3 production, do not assume the private Core checkout already
exists. On the trusted Core, use the trusted-owner rollout:

```bash
cd /home/debian/execution-fabric-bootstrap
git pull --ff-only

sudo bash deploy/rollout_trusted_owner_core_from_bootstrap.sh \
  --owner tcjj3 \
  --model-profile openrouter-gpt56-sol
```

This wrapper handles both first-time private checkout materialization and later
fast-forward refreshes, then hands off to the private trusted-owner Core rollout. It also
refuses to continue when the host lacks trusted-Core production state.

Do not replace it with a direct call to an internal script under
`/home/debian/ExecutionFabric-prod` unless that checkout has already been
proven to exist and the private runbook explicitly calls for the second stage.

## Refresh an existing private checkout

Do not run a plain `git pull` against a private checkout whose origin is a
clean HTTPS URL. The remote intentionally contains no persistent credential, so
Git will prompt for a GitHub username/password and a cancelled fetch can leave
`origin/main` stale while later commands misleadingly report "up to date".

Use the public refresh helper instead:

```bash
python3 refresh_checkout.py \
  --issuer YOUR_READ_APP_ID_OR_CLIENT_ID \
  --installation-id YOUR_READ_INSTALLATION_ID \
  --key ~/.config/execution-fabric/secrets/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --checkout ~/ExecutionFabric-prod \
  --ref main
```

The helper fails closed unless:

- the checkout is a Git working tree;
- the working tree is clean;
- the current branch exactly matches `--ref`;
- `origin` is the expected credential-free GitHub HTTPS URL.

It requests a single-repository `contents:read` installation token, passes it
to `git fetch` only through transient `GIT_ASKPASS`, disables terminal
credential prompts, fast-forwards with `git merge --ff-only`, verifies the
resulting HEAD, and revokes the token afterwards. The token is never written
into `.git/config` or the remote URL.

## Optional branch or tag

To bootstrap a particular branch or tag:

```bash
python3 bootstrap.py \
  --issuer YOUR_ISSUER \
  --installation-id YOUR_INSTALLATION_ID \
  --key ~/.config/execution-fabric/secrets/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --dest ~/ExecutionFabric \
  --ref main
```

## Tests

The test suite uses only the Python standard library and performs no live
GitHub operations:

```bash
python3 -m unittest discover -s tests -v
```

## What this repository deliberately does not do

It does not:

- store GitHub credentials;
- distribute the GitHub App private key;
- authenticate ordinary EF workers;
- expose a network credential-broker endpoint;
- grant repository write access;
- provision servers;
- replace Execution Fabric's managed-plane secret broker.

Once a trusted EF Core has been bootstrapped, worker repository access should
be delivered by the managed credential broker using worker identity, policy,
run/lease/fencing context, and short-lived repository-scoped credentials.


## Ordinary worker: broker-mediated private Git access

An ordinary worker does **not** receive the GitHub App private key. It uses
`worker_git.py` from this public repository and an EF worker enrollment token.

The broker URL must use HTTPS. For a private/self-signed broker certificate,
copy only the public certificate to the worker and pass it with `--ca-file`.

A worker operation is bound to the current EF run lease:

```text
worker token
+ run_id
+ lease_id
+ fencing_token
+ exact repository declared by run.source
        |
        v
EF Core credential broker
        |
        v
single-repository contents:read GitHub token
```

Example read-only probe:

```bash
python3 worker_git.py \
  --broker https://EF_CORE_HOST:9443 \
  --ca-file ~/ef-broker.crt \
  --worker-token-file ~/.config/execution-fabric/worker-token \
  --run-id RUN_ID \
  --lease-id LEASE_ID \
  --fencing-token FENCING_TOKEN \
  --repo tcjj3/ExecutionFabric \
  ls-remote
```

Example clone:

```bash
python3 worker_git.py \
  --broker https://EF_CORE_HOST:9443 \
  --ca-file ~/ef-broker.crt \
  --worker-token-file ~/.config/execution-fabric/worker-token \
  --run-id RUN_ID \
  --lease-id LEASE_ID \
  --fencing-token FENCING_TOKEN \
  --repo tcjj3/ExecutionFabric \
  clone --dest ~/ExecutionFabric
```

The GitHub token is delivered only in the HTTPS response, used through a
temporary `GIT_ASKPASS` helper, and actively revoked through the broker in a
`finally` path after the Git operation. It is not persisted in the Git remote.


## Automatic worker mode

For steady-state operation, use `worker_agent.py` instead of manually passing
`run_id`, `lease_id`, and `fencing_token`.

The worker authenticates with its long-lived **EF enrollment token**, claims a
queued Git materialization task from the Core, receives a repository-scoped
GitHub credential, fetches the requested revision, reports completion, and
revokes the GitHub credential.

One-shot:

```bash
python3 worker_agent.py \
  --broker https://EF_CORE:9443 \
  --ca-file ~/.config/execution-fabric/broker/broker.crt \
  --worker-token-file ~/.config/execution-fabric/worker-token \
  --dest-root ~/ef-sources
```

Long-running pull worker:

```bash
python3 worker_agent.py \
  --broker https://EF_CORE:9443 \
  --ca-file ~/.config/execution-fabric/broker/broker.crt \
  --worker-token-file ~/.config/execution-fabric/worker-token \
  --dest-root ~/ef-sources \
  --loop \
  --idle-sleep 10
```

A systemd template is provided at:

```text
deploy/execution-fabric-worker-git.service.example
```

The worker still never receives the GitHub App private key, a personal PAT, or
a personal GitHub SSH key.


## Interactive execution worker

The pull worker can optionally execute bounded exact-commit Python/pytest experiments for the private ExecutionFabric Interactive Execution Loop. This is disabled by default and requires Bubblewrap plus the explicit `--allow-interactive-exec` service flag. Network and Python dependency installation have separate opt-ins.

See [Interactive Execution Worker](docs/INTERACTIVE_EXECUTION_WORKER.md).

## Trusted-owner worker upgrade

Upgrade an existing production worker once, without re-entering or replacing
any model API key:

~~~bash
cd /home/debian/ai-workspaces/.execution-fabric-bootstrap
git pull --ff-only

sudo bash deploy/rollout_trusted_owner_worker.sh
~~~

After this succeeds, new valid model profile files can be added under the
protected profile directory without reinstalling the worker service.

## Persistent model-profile authority

Once a worker service is installed with:

~~~text
--model-profile-dir <protected-dir>
--allow-all-model-profiles
~~~

any valid server-owned profile file in that directory can be used without
reinstalling the worker service. Profile files must still be worker-owned,
non-symlink files with mode 0400 or 0600, and each profile still constrains its
own allowed model IDs.

`deploy/rollout_model_http_worker.sh` installs/replaces a profile and only
reinstalls the worker when this persistent authority is not already present.

## Canonical deployment runbooks

For future rebuilds, use the runbooks instead of reconstructing commands from
chat history:

- [AI / Operator start here](docs/AI_OPERATOR_START_HERE.md) — role selection,
  source-of-truth routing and security invariants for cross-platform handoff.

- [New Worker deployment](docs/NEW_WORKER_RUNBOOK.md) — fresh ordinary worker,
  handoff archive, pull-only networking, systemd installation, validation and
  multi-repository behavior.
- [Worker systemd install](docs/SYSTEMD_WORKER_INSTALL.md) — lower-level worker
  installer reference.
- Fresh or additional trusted Core deployments are documented in the private
  ExecutionFabric repository at `docs/SECOND_CORE_RUNBOOK.md`.

The intended runtime direction is always:

```text
worker ---> trusted EF Core:9443/tcp
```

The Core does not require SSH access to workers.


## Controlled GitHub write-back

The public worker client also supports a human-approved, one-shot write path:

```bash
python3 worker_git_push.py \
  --broker https://EF_CORE:9443 \
  --ca-file ~/.config/execution-fabric/broker/broker.crt \
  --worker-token-file ~/.config/execution-fabric/broker/worker-token \
  --grant-id gwg_... \
  --repo-path /path/to/local/repository
```

The worker never receives the GitHub Write App token. The Core verifies the
frozen grant and Git bundle, performs the exact SHA -> exact branch push, and
revokes the write credential.

See [Controlled GitHub push](docs/CONTROLLED_GITHUB_PUSH.md).

Before creating a short-lived human write grant, update this public bootstrap
checkout and verify `worker_git_push.py` is present. This prevents deployment
drift from consuming the approval window before the worker reaches the broker.
