# execution-fabric-bootstrap

Small direct helper for GitHub App authentication.

This repository no longer contains or deploys an Execution Fabric credential
broker, worker enrollment plane, write grants, leases/fencing, supervisor
gateway, relay authority, or any second permission system.

## Authority model

GitHub is the authority.

The installation token inherits exactly the permissions and repository scope of
the GitHub App installation. This helper does not narrow, broaden, re-approve,
or reinterpret those permissions.

## Clone

```bash
python3 bootstrap.py \
  --issuer YOUR_APP_ID_OR_CLIENT_ID \
  --installation-id YOUR_INSTALLATION_ID \
  --key /path/to/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --dest ~/ExecutionFabric
```

## Refresh

```bash
python3 refresh_checkout.py \
  --issuer YOUR_APP_ID_OR_CLIENT_ID \
  --installation-id YOUR_INSTALLATION_ID \
  --key /path/to/github-app.pem \
  --repo tcjj3/ExecutionFabric \
  --checkout ~/ExecutionFabric \
  --ref main
```

For ordinary interactive work, standard `gh`, Git SSH, or Git credential
configuration is also valid. Execution Fabric does not require this helper.

There is intentionally no worker daemon in this repository.
