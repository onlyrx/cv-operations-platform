# Security policy

## Reporting a vulnerability

Do not disclose exploitable vulnerabilities in a public issue. Use the hosting
provider's private security-advisory feature and include the affected version,
reproduction steps, impact and any suggested mitigation. Maintainers should
acknowledge a complete report within five business days.

## Deployment expectations

- Set `CVOPS_BOOTSTRAP_ADMIN_PASSWORD`; the platform has no production default.
- `CVOPS_INSECURE_LOCAL_BOOTSTRAP=1` is restricted to the loopback-only local
  experience compose file. Never enable it on a network-accessible deployment.
- Store `CVOPS_MASTER_KEY` in a secret manager and keep it stable across
  restarts and replicas.
- Enable HTTPS and `CVOPS_COOKIE_SECURE=true` outside local development.
- Keep `CVOPS_ALLOW_TEST_IDENTITY=false` in every non-QA environment.
- Scope Kubernetes and external-service credentials to the minimum permissions.
- Do not publish `server/data`, runtime logs, exported evidence or model assets.

Only the latest tagged release receives security fixes unless a release note
states otherwise.
