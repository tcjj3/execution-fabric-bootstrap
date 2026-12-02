# Worker systemd install

The public bootstrap repository contains:

```text
deploy/install_worker_agent.sh
```

It installs the self-claiming Git worker as a systemd service.

Example:

```bash
sudo bash deploy/install_worker_agent.sh \
  --user root \
  --bootstrap-dir /root/execution-fabric-bootstrap \
  --broker https://142.44.137.105:9443 \
  --ca-file /root/.config/execution-fabric/broker/broker.crt \
  --worker-token-file /root/.config/execution-fabric/broker/worker-token \
  --dest-root /root/ef-sources
```

The worker service needs only the EF enrollment token and broker CA/public
certificate. It never stores the GitHub App private key.


## Network direction

This worker is pull-based. It only needs outbound HTTPS access to the EF Core
broker, normally TCP/9443.

The EF Core does not need SSH access to this worker. Keep worker TCP/22 under
the operator's existing administration allowlist; do not add the Core merely
for Execution Fabric operation.

One-time inputs on the worker are:

- EF worker enrollment token (secret, mode 0600);
- broker CA/public certificate;
- this public bootstrap repository.

After that, run/lease/fencing and GitHub repository credentials are obtained
dynamically from the Core over HTTPS.


## Install directly from a Core handoff archive

If the Core prepared a worker handoff archive, the worker can install itself in
one command:

```bash
bash deploy/install_worker_from_handoff.sh \
  --archive /root/racknerd-f6a64b.tar.gz \
  --broker https://142.44.137.105:9443 \
  --user root \
  --bootstrap-dir /root/execution-fabric-bootstrap \
  --dest-root /root/ef-sources
```

The script extracts only the EF worker token and broker certificate into the
worker configuration directory, applies restrictive file modes, and installs
the pull worker systemd service. No inbound SSH from the Core is involved.


## Interactive execution opt-in

Install Bubblewrap first:

~~~bash
apt-get update
apt-get install -y bubblewrap python3-venv
~~~

Then add:

~~~text
--allow-interactive-exec
~~~

to the installer command.

Optional and independent:

~~~text
--allow-interactive-network
--allow-python-deps
~~~

The installer fails closed if the extra flags are used without
`--allow-interactive-exec`. Interactive execution continues to use the same
worker enrollment token and outbound worker -> Core broker path. It does not
require inbound Core SSH and does not place GitHub App credentials on the
worker.

See `docs/INTERACTIVE_EXECUTION_WORKER.md`.
