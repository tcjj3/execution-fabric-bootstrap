# Security policy and trust boundary

## Purpose

`execution-fabric-bootstrap` exists only to cross the initial trust boundary
for a **fresh trusted Execution Fabric Core** that does not yet have the
private Execution Fabric repository.

It must remain usable without Execution Fabric already being installed.

## Secrets that must never enter this repository

Do not commit, upload, paste into issues, or add to examples:

- GitHub App private keys (`*.pem`, `*.key`);
- GitHub App installation access tokens;
- personal access tokens;
- personal SSH private keys;
- deploy keys;
- `.env` files containing credentials.

The `.gitignore` provides defensive patterns, but ignore rules are not a
security boundary.

## Trusted Core versus worker

The GitHub App private key belongs only in the trusted controller / credential
broker domain.

```text
trusted Core
  MAY hold: GitHub App private key

ordinary worker
  MUST NOT hold:
    GitHub App private key
    personal PAT
    personal SSH private key
    persistent installation token
```

An ordinary worker should later receive only the credential necessary for its
authorized operation, scoped by repository, permission and lifetime.

## Token narrowing

The bootstrap requests an installation access token with both:

```json
{
  "repositories": ["<single repository>"],
  "permissions": {
    "contents": "read"
  }
}
```

This is intentionally narrower than the GitHub App installation's outer
repository selection.

## Token handling

`bootstrap.py`:

1. signs a short-lived GitHub App JWT;
2. requests a one-repository, read-only installation token;
3. supplies that token to Git via a temporary `GIT_ASKPASS` environment;
4. verifies that the persisted origin URL contains no token;
5. attempts immediate token revocation in a `finally` path.

The token is not printed and is not embedded in the clone URL.

The installation token exists transiently in process memory/environment while
Git is running. Therefore this bootstrap is intended for a trusted Core, not an
untrusted worker or hostile multi-tenant host.

## Private-key filesystem permissions

On POSIX systems the bootstrap refuses a private key that is group- or
world-accessible.

Recommended placement:

```bash
install -d -m 700 ~/.config/execution-fabric/secrets
install -m 600 app.pem \
  ~/.config/execution-fabric/secrets/github-app.pem
```

## Reporting a vulnerability

Do not include secrets, live tokens, private keys, or private repository
contents in a public issue. Revoke/rotate exposed credentials first, then use a
private reporting channel available to the repository owner.
