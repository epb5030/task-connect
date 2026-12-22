# Security policy

## Reporting a vulnerability

Please **don't** open a public issue for security problems.

Report them privately through GitHub instead: on this repository, go to
**Security → Report a vulnerability** (or use
<https://github.com/epb5030/task-connect/security/advisories/new>).

Include what you found, how to reproduce it, and what an attacker could do with it.
You'll get a reply within a week. Fixes are released as a new version, and the
advisory is published once a fix is available.

## Supported versions

Only the latest release and the `main` branch get security fixes.

## Scope

task-connect handles API credentials for OpenProject, Habitica, Google Tasks,
1Password and Tailscale. Of particular interest:

- credentials or task contents leaking into logs, error messages or the Docker image
- the GitHub Actions workflows (secret exposure, untrusted pull requests)
- requests sent to a server other than the configured ones
