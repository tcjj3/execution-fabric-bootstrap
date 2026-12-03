# Interactive Execution Worker

This public repository contains the ordinary-worker implementation for the
Execution Fabric Interactive Execution Loop.

The feature is **opt-in**. Existing Git materialization workers keep their
original behavior unless the service is installed with:

~~~text
--allow-interactive-exec
~~~

## Trust boundary

An interactive worker receives only the same ordinary worker material:

~~~text
EF enrollment token
broker CA/public certificate
public execution-fabric-bootstrap code
~~~

It must not receive:

- Read App private key;
- Write App private key;
- PAT;
- GitHub SSH private key;
- deploy key;
- long-lived GitHub installation token.

Repository credentials remain lease-bound and are issued/revoked by trusted
Core.

## Required packages

For Debian/Ubuntu interactive execution:

~~~bash
apt-get update
apt-get install -y \
  python3 \
  python3-venv \
  git \
  ca-certificates \
  bubblewrap
~~~

`python3-venv` is only strictly required when dependency installation is
enabled, but installing it up front makes the worker ready for both modes.

## Execution model

The worker does not execute model-supplied shell source.

An InteractiveExecutionSpec selects a server-owned runner profile:

~~~text
python
pytest
repository_script
model_http
~~~

The worker materializes the exact Git commit from the EF lease, exports tracked
files into a fresh temporary workspace and constructs the process itself.

Examples:

~~~text
python profile
  -> python /workspace/<entrypoint> <args...>

pytest profile
  -> python -m pytest <declared-target> <args...>
~~~

The model cannot replace `python` with an arbitrary executable through the
protocol.

## Bubblewrap

Interactive runs require `bwrap`.

The sandbox:

- unshares namespaces;
- clears the inherited process environment;
- mounts only required system runtime paths;
- exposes the exported source snapshot as writable `/workspace`;
- uses a temporary HOME/TMP;
- excludes EF/GitHub worker credentials;
- isolates networking by default.

The source-materialization checkout itself is not used as the execution
workspace.

## Network

Default:

~~~text
network_mode = none
~~~

A request using:

~~~text
network_mode = system_default
~~~

is accepted by the worker only if the service was installed with:

~~~text
--allow-interactive-network
~~~

Trusted Core has an independent mailbox policy ceiling. Both sides must allow
network.

## Python dependencies

A request may point to a repository-relative requirements file.

The worker accepts that only when installed with:

~~~text
--allow-python-deps
~~~

It creates an ephemeral `.ef-venv` inside the sandbox workspace and installs
the declared requirements there.

The venv is not returned as an artifact.

## Server-owned model profiles

For `model_http`, the API credential remains in a worker-owned profile file.
A production worker can be installed with:

~~~text
--model-profile-dir /home/debian/.config/execution-fabric/model-profiles
--allow-all-model-profiles
~~~

This means any **valid local profile file** in that protected directory may be
selected without another service reinstall. It does not mean arbitrary
credentials or arbitrary models are accepted: ownership/mode checks and the
profile's own `allowed_models` restriction remain enforced.

## Evidence

Interactive code failures are evidence, not worker crashes.

A normal attempt returns:

- status: succeeded / failed / timed_out;
- exact source commit;
- runner/network mode;
- return code;
- bounded stdout/stderr;
- environment attestation;
- bounded artifact contents and SHA-256;
- canonical evidence SHA-256.

An experiment returning exit code 1 therefore completes the EF run with
`status=failed` inside the interactive receipt. The model can read that failure
and repair the next code revision.

Infrastructure errors still use the EF run failure path.

## Install

Existing worker, interactive execution enabled but network/dependencies kept
off:

~~~bash
sudo bash deploy/install_worker_agent.sh \
  --user debian \
  --bootstrap-dir /home/debian/execution-fabric-bootstrap \
  --broker https://CORE:9443 \
  --ca-file /home/debian/.config/execution-fabric/broker/broker.crt \
  --worker-token-file /home/debian/.config/execution-fabric/broker/worker-token \
  --dest-root /home/debian/ef-sources \
  --allow-interactive-exec
~~~

Network-enabled test server:

~~~text
add --allow-interactive-network
~~~

Python dependency installation:

~~~text
add --allow-python-deps
~~~

Those flags do not create GitHub write authority.

## Backward compatibility

Historical managed Git leases may omit `request.payload`. If such a lease has a
valid Git source, the worker interprets it only as the original
`source_materialize` operation.

`interactive_execute` is never inferred from missing fields. It requires an
explicit handler, spec and spec hash.

## AI takeover

A fresh AI/operator should first read:

~~~text
docs/AI_OPERATOR_START_HERE.md
~~~

For interactive execution specifically, read this file and then the private
ExecutionFabric:

~~~text
docs/INTERACTIVE_EXECUTION_LOOP.md
docs/PRODUCTION_GIT_AUTHORITY_PROFILE.yaml
~~~

The private production profile is authoritative for whether this capability is
actually deployed on any worker.
