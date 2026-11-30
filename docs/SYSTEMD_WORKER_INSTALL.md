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
