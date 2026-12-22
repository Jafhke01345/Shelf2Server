# Security Policy

## Supported versions

Security fixes are made on the latest release line only. Please upgrade to the newest
release (or the latest `ghcr.io/jafhke01345/shelf2server` image) before reporting.

| Version          | Supported |
| ---------------- | --------- |
| latest release   | yes       |
| older releases   | no        |

## Reporting a vulnerability

**Please do not open a public issue, pull request or discussion for security problems.**

Report privately through GitHub's private vulnerability reporting:

1. Go to the repository's **Security** tab → **Advisories** →
   **[Report a vulnerability](https://github.com/Jafhke01345/Shelf2Server/security/advisories/new)**.
2. Include:
   - the affected version / image digest and how you run it (Docker, Helm, bare Python, OS);
   - a description of the issue and its impact;
   - step-by-step reproduction or a proof of concept;
   - any suggested fix or mitigation.

Only the maintainers and you can see the report. We will coordinate the fix, the
release and the GitHub Security Advisory (and request a CVE where appropriate) with you
in that private thread, and credit you unless you prefer otherwise.

### What to expect

- Acknowledgement within **5 working days**.
- An initial assessment (confirmed / not reproducible / out of scope) within **14 days**.
- For confirmed issues, a fix or mitigation as soon as practical; we aim for **90 days**
  or less before public disclosure, sooner for actively exploited issues.

## Scope

In scope: the `shelf2server` Python package, its web UI and API, the official container
image, the Helm chart under `deploy/helm/`, and the release/signing pipeline.

Out of scope: vulnerabilities in third-party tools Shelf2Server invokes (MakeMKV,
HandBrake, FFmpeg, MKVToolNix, Jellyfin) — please report those upstream — and setups that
deliberately disable authentication (`--no-auth`) on an untrusted network.

## Verifying release images

Release images are signed with Sigstore cosign (keyless) and ship with SLSA provenance and
an SPDX SBOM:

```sh
cosign verify ghcr.io/jafhke01345/shelf2server:<version> \
  --certificate-identity-regexp '^https://github.com/Jafhke01345/Shelf2Server/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```
