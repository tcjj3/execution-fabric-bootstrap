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
