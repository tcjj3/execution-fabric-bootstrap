# New Worker deployment runbook

This is the canonical path for adding a fresh ordinary Execution Fabric Git
worker without needing the original chat history.


If an AI agent is taking over from another platform/account, read
`docs/AI_OPERATOR_START_HERE.md` first. It distinguishes ordinary-worker
procedures from trusted-Core/App policy and points current production Core
questions to the private ExecutionFabric authority profile.

The worker is pull-based. It does **not** need the GitHub App private key, a
personal PAT, a GitHub SSH key, or inbound SSH access from the Core.

## Runtime network direction

```text
worker  --->  trusted EF Core:9443/tcp
```

The worker may keep TCP/22 restricted to the operator's existing administration
allowlist. The Core does not need SSH access to the worker.

## What the worker receives once

The Core prepares a handoff archive containing only:

```text
worker-token
broker.crt
manifest.txt
```

The worker token is secret. The broker certificate is public.

Do not put the GitHub App private key, installation tokens, PATs, GitHub SSH
private keys, or lease.json into the handoff.

## 1. Prepare the fresh worker

Debian/Ubuntu:

```bash
apt-get update
apt-get install -y python3 git ca-certificates
```

## 2. Clone the public bootstrap repository

```bash
cd ~
git clone https://github.com/tcjj3/execution-fabric-bootstrap.git
cd execution-fabric-bootstrap

python3 -m unittest discover -s tests -v
```

This step requires no private GitHub credential.

## 3. Obtain the handoff archive

On the Core, the operator prepares it with:

```bash
cd ~/ExecutionFabric-prod
source .venv/bin/activate

bash deploy/systemd/prepare_worker_handoff.sh \
  --registry ~/.local/state/execution-fabric/managed.sqlite3 \
  --resource-id worker-01 \
  --broker-cert ~/.config/execution-fabric/tls/broker.crt \
  --out-dir ~/.config/execution-fabric/handoffs/worker-01 \
  --label linux \
  --label healthy \
  --label git-worker \
  --ipv4
```

The result is:

```text
~/.config/execution-fabric/handoffs/worker-01.tar.gz
```

Transfer that archive to the worker using the operator's existing secure
administration path. The Core does not need access to worker TCP/22.

Example destination on a root-managed worker:

```text
/root/worker-01.tar.gz
```

## 4. Confirm the broker is reachable

If the broker certificate has already been separately copied, test:

```bash
curl \
  --cacert /path/to/broker.crt \
  https://CORE_IP_OR_HOST:9443/healthz
```

Expected:

```json
{"status":"ok"}
```

If the worker cannot reach the broker, fix the Core/provider firewall or route
before installing the service.

## 5. Install directly from the handoff archive

For a root worker:

```bash
cd /root/execution-fabric-bootstrap
git pull --ff-only

bash deploy/install_worker_from_handoff.sh \
  --archive /root/worker-01.tar.gz \
  --broker https://CORE_IP_OR_HOST:9443 \
  --user root \
  --bootstrap-dir /root/execution-fabric-bootstrap \
  --dest-root /root/ef-sources
```

The installer:

1. extracts the worker token and broker certificate;
2. installs the token with mode 0600;
3. installs the broker certificate;
4. writes the systemd unit;
5. enables and starts the pull worker;
6. fails with recent journal output if startup fails.

## 6. Verify the worker service

```bash
systemctl is-active execution-fabric-worker-git.service

systemctl --no-pager --full status \
  execution-fabric-worker-git.service
```

Expected state:

```text
active
```

Useful logs:

```bash
journalctl \
  -u execution-fabric-worker-git.service \
  -n 100 \
  --no-pager
```

## 7. Submit a validation task from the Core

On the Core:

```bash
ef-git-submit \
  --registry ~/.local/state/execution-fabric/managed.sqlite3 \
  --repo tcjj3/ExecutionFabric \
  --ref main \
  --label-all git-worker \
  --network-view ipv4
```

The worker should claim the task automatically. No run_id, lease_id,
fencing_token, or lease.json is manually copied to the worker.

## 8. Verify materialized source on the worker

Default root-worker path:

```bash
DIR=/root/ef-sources/tcjj3/ExecutionFabric

test -d "$DIR/.git"

git -C "$DIR" rev-parse HEAD
git -C "$DIR" remote get-url origin
```

Expected origin:

```text
https://github.com/tcjj3/ExecutionFabric.git
```

Credential-leak check:

```bash
if grep -E 'ghs_|github_pat_|x-access-token' \
  "$DIR/.git/config" >/dev/null 2>&1
then
  echo "CREDENTIAL LEAK DETECTED"
  exit 1
fi
```

## 9. Multi-repository behavior

The same worker identity may materialize multiple private repositories.

It does **not** receive permanent permission to all of them. For every leased
task the Core separately checks:

```text
worker identity
+ current run
+ lease_id
+ fencing_token
+ exact run.source.repository
+ broker allowlist
+ contents:read ceiling
```

The GitHub installation credential is short-lived and repository-scoped, and
the worker asks the Core to revoke it after the Git operation.

## 10. Adding another worker

Repeat the Core handoff step with a unique resource ID:

```text
worker-02
worker-03
...
```

Each worker receives its own EF enrollment token.

Do not copy worker-01's token to another machine.

## 11. Token replacement / compromised worker

If a worker token is exposed:

1. stop that worker service;
2. create a new worker identity/handoff with a new resource ID or re-enrollment
   policy;
3. install the replacement token;
4. restart the worker service;
5. remove/retire the old worker identity from operational use.

GitHub App private-key rotation is not required unless that Core-side secret was
also exposed.

## Final checklist

```text
Public bootstrap repo cloned                    [ ]
Worker token installed mode 600                 [ ]
Broker certificate installed                    [ ]
Worker -> Core:9443 reachable                    [ ]
Core -> Worker:22 not required                   [ ]
Worker systemd service active                    [ ]
Worker has no GitHub App private key             [ ]
Validation task completes                        [ ]
Git origin is clean HTTPS                        [ ]
No GitHub credential in .git/config              [ ]
```

If this worker will also participate in human-approved controlled writes, verify
the public push client is present before starting any short-lived write grant:

```bash
cd /path/to/execution-fabric-bootstrap
git pull --ff-only
test -f worker_git_push.py
python3 -m py_compile worker_git_push.py
```

The presence of `worker_git_push.py` does not itself grant GitHub write
authority. The client still requires a Core-side one-shot grant bound to the
exact worker/repository/commit/ref.

For host directories bind-mounted into a containerized Open Terminal, create
any linked Git worktree that the host EF Worker will use from the **host**
namespace. Container-created linked worktrees may contain absolute gitdir
pointers that the host cannot resolve.


## Optional: interactive execution capability

A new ordinary worker does not automatically execute experiments.

To make the resource eligible for Interactive Execution:

1. install `bubblewrap`;
2. optionally install `python3-venv` when dependency installation is desired;
3. reinstall the worker service with `--allow-interactive-exec`;
4. add `--allow-interactive-network` only when real network experiments are
   intentionally allowed;
5. add `--allow-python-deps` only when declared Python dependency installation
   is intentionally allowed;
6. add the exact resource ID to trusted Core Interactive Execution mailbox
   policy.

The GitHub execution request must still select that exact `resource_id`.
Labels alone are not accepted by the mailbox policy.

Read `docs/INTERACTIVE_EXECUTION_WORKER.md` before enabling this capability.
